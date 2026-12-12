---
slug: fair-task-scoping-difficulty-quotas-and-commit-slicing
kind: spec
status: approved
approved_by: @cc4i
approved_on: 2026-12-12
---

# Spec: Fair Task Scoping, Difficulty Quotas, and Quality-First Commit Slicing

**Linked Intent**: [`2026-12-12-fair-task-scoping-difficulty-quotas-and-commit-slicing-intent.md`](../intent/2026-12-12-fair-task-scoping-difficulty-quotas-and-commit-slicing-intent.md)  
**Author**: @cc4i (with Spec Architect)  
**Date**: 2026-12-12  

---

## 1. Overview & Scope

- **Summary**: Re-calibrates `swe-ai-bench` task mining, selection, commit slicing, and runner timeout scheduling for `v1.7.0` so mined benchmark suites fit realistic agent execution budgets, balance `Easy` / `Medium` / `Hard` composition when mining more than three tasks (`30% / 50% / 20%` default with strict no-Hard-backfill shortfall enforcement), decompose multi-concern commits via a quality-first LLM-default Hybrid Hunk-Indexed Commit Slicer (`slicer.py`), and align opt-in execution timeouts (`--timeout auto`) with per-task effort budgets (`300s / 600s / 900s`).
- **Target Users**: Benchmark operators, model and harness evaluation engineers, and repository maintainers curating reproducible private SWE suites.
- **In Scope**:
  1. Effort-calibrated size bounds (`--min-lines` default `5`, `--max-lines` default `250` effective, `--max-files` default `6`, `--max-hunks` default `24`, `--max-test-lines` default `1000`), language verbosity normalization (`1.0x` concise vs `1.3x` verbose), and composite `effort_score` (`0..100`) tiering (`Easy`, `Medium`, `Hard`).
  2. Configurable difficulty quota allocation (`--difficulty-mix`, default `"30,50,20"`) for `max_tasks > 3` with strict shortfall capping (never backfilling unmet `Easy`/`Medium` slots with extra `Hard` tasks) and per-tier shortfall reporting in `MiningSummary` and CLI output.
  3. Quality-first, LLM-default Hybrid Hunk-Indexed Commit Slicing (`CommitSlicer` in `src/swe_ai_bench/slicer.py`), invoked automatically on quota shortfalls (unless `--no-slice`) and directly via `swe-ai-bench slice-tasks`, with strict line-subset verification, `WorktreeSandbox` fail-on-base/pass-on-oracle verification (bounded 1 retry), `refiner.verify_synthesized_prompt` anti-leakage verification, and audit provenance (`task_origin`, `parent_commit`, `slicer_model`).
  4. Effort-aligned per-task timeout metadata (`recommended_timeout_seconds` `300 / 600 / 900`) stored in `meta.json` (`20`-key `v1.7.0` schema) and loaded by `TaskLoader`, consumed via `swe-ai-bench run --timeout auto` with full backward compatibility for legacy task folders.
- **Out of Scope**:
  1. Standalone non-commit synthetic task generation from scratch (every task must originate from real repository commit diffs).
  2. Multi-repository suite pooling across multiple `--repo` paths in one command.
  3. `v1.6.0` CPRT/audit follow-ups (Tier-1 unmeasured cache-write badge, Resolved-Only Cost column, Go baseline compile-failure test accounting, Haiku cache-read catalog update).
  4. Retroactive mutation or re-grading of existing `bench-results/` archives.

---

## 2. User Stories & Acceptance Criteria (Gherkin Scenarios)

### Story 1: Effort-Calibrated Size Scoping, Language Verbosity Normalization, and Minimum Floor
**As a** benchmark operator mining tasks from polyglot repositories  
**I want** default miner bounds and difficulty grading to filter trivial 1–4 line noise and oversized commits, normalize verbose languages like Go/TypeScript, and avoid penalizing thorough test suites  
**So that** mined suites span reproducible `Easy`, `Medium`, and `Hard` tasks calibrated to real agent effort.

#### Scenario 1.1: Default floor rejects trivial commits and normalizes verbose Go fixes without penalizing thorough tests
```gherkin
Given a Go repository containing:
  | commit | src_files | raw_src_lines | hunks | test_added_lines | language |
  | c_tiny | 1 | 3 | 1 | 8 | go |
  | c_go_welltested | 2 | 82 | 6 | 515 | go |
When the operator runs `swe-ai-bench mine-tasks --repo <repo> --output <out> --no-slice`
Then `c_tiny` is rejected under `size_bounds` because `raw_src_lines` (3) is below default `min_src_lines` (5)
And `c_go_welltested` yields `effective_src_lines = round(82 / 1.3) = 63`, passes `max_test_added_lines` (1000), and is graded "Medium" rather than rejected for test verbosity
And `meta.json` for `c_go_welltested` records `effective_src_lines: 63` and `recommended_timeout_seconds: 600`.
```

#### Scenario 1.2: Python commit exceeding Hard effective envelope is rejected by default
```gherkin
Given a Python commit changing 260 raw production lines (`effective_src_lines = 260`) across 3 files and 10 hunks
When the operator runs `swe-ai-bench mine-tasks --repo <repo> --output <out> --no-slice`
Then the commit is rejected under `size_bounds` because `260 > 250` (`max_src_lines`)
And passing `--max-lines 400` permits the commit and classifies it as "Hard" with `recommended_timeout_seconds: 900`.
```

#### Scenario 1.3: Invalid CLI size bounds fail fast with exit code 2
```gherkin
Given any CLI invocation of `swe-ai-bench mine-tasks`
When the operator supplies `--min-lines 0`, `--max-lines 3 --min-lines 5`, `--max-hunks 0`, or `--max-test-lines 0`
Then the CLI prints an actionable validation error to stderr and exits with code 2 before scanning git history or touching disk.
```

---

### Story 2: Configurable Difficulty Quotas & Strict Shortfall Cap for `N > 3`
**As a** benchmark engineer running multi-model comparisons on more than 3 tasks  
**I want** `balanced` mining for `N > 3` to enforce a configurable `Easy / Medium / Hard` quota mix (default `30/50/20`) and refuse to backfill unmet `Easy`/`Medium` slots with extra `Hard` tasks  
**So that** Pass@1 and CPRT reflect balanced engineering workloads rather than an 80% Hard challenge skew.

#### Scenario 2.1: Balanced mining enforces 30/50/20 quotas for N=5 and N=10
```gherkin
Given a repository pool containing at least 4 Easy, 6 Medium, and 5 Hard valid commits
When the operator runs `mine_tasks_with_summary` with `strategy="balanced"`, `max_tasks=5` (and default `difficulty_mix=(30, 50, 20)`)
Then the selected suite contains exactly 1 Easy, 3 Medium, and 1 Hard task while prioritizing category and source-file diversity within each tier
And when run with `max_tasks=10`, the selected suite contains exactly 3 Easy, 5 Medium, and 2 Hard tasks.
```

#### Scenario 2.2: Strict shortfall cap never backfills unmet Easy/Medium slots with extra Hard tasks
```gherkin
Given a repository containing 0 Easy, 1 Medium, and 5 Hard valid commits after `--no-slice`
When the operator runs `swe-ai-bench mine-tasks --repo <repo> --output <out> --max-tasks 5 --no-slice`
Then the difficulty quota targets `{Easy: 1, Medium: 3, Hard: 1}`
And `selected_tasks` contains at most 1 Medium and 1 Hard task (2 total, never 4 Hard tasks)
And `summary.difficulty_shortfalls` reports `{"Easy": 1, "Medium": 2}` and CLI stdout prints the shortfall warning explicitly.
```

#### Scenario 2.3: N <= 3 and custom `--difficulty-mix` edge cases and validation
```gherkin
Given `max_tasks=3` with `strategy="balanced"`
Then quota filtering is disabled (`difficulty_quotas is None`) and existing category-round-robin diversity applies
When `max_tasks=6` and the user passes `--difficulty-mix 40,40,20`
Then targets allocate `{Easy: 2, Medium: 3, Hard: 1}` (Hamilton remainder prioritizing `Medium > Easy` while capping `Hard`)
When the user passes `--difficulty-mix 50,50` or `50,50,10` (not 3 non-negative integers summing to 100) or negative integers
Then CLI exits with code 2 before scanning commits.
```

---

### Story 3: Quality-First, LLM-Default Hybrid Hunk-Indexed Commit Slicing & Standalone `slice-tasks`
**As a** maintainer of a squash-heavy repository lacking small standalone commits  
**I want** `mine-tasks` (on quota shortfall by default, unless `--no-slice`) and standalone `slice-tasks` to use an isolated CLI coding agent to semantically group commit hunks and tests, reconstruct real git diffs in Python, and verify every slice in a clean worktree  
**So that** multi-concern commits yield authentic, oracle-verified `Easy` and `Medium` benchmark tasks without inventing code or test assertions.

#### Scenario 3.1: Default LLM-assisted shortfall slicing fills unmet Easy/Medium slots
```gherkin
Given a squash-heavy repository with 0 Easy, 1 Medium, 1 Hard passing normal bounds plus a 280-line multi-concern commit mixing two independent features inside `tui/model.go` and `tui/model_test.go`
When the operator runs `swe-ai-bench mine-tasks --repo <repo> --output <out> --max-tasks 5 --verify` without `--no-slice`
Then normal selection takes the 1 Medium + 1 Hard commit and detects shortfall `{Easy: 1, Medium: 2}`
And `CommitSlicer` indexes hunks (`H1..Hk`) and test blocks (`T1..Tm`) from the 280-line parent commit, invokes the isolated slicer adapter to emit valid slice JSON selections and scoped `prompt_md`, and assembles patches deterministically via `git diff`
And every retained slice passes strict commit-line-subset verification, target tier bounds (`Easy` or `Medium`), `WorktreeSandbox` fail-on-base + pass-on-oracle verification, and `verify_synthesized_prompt` anti-leakage check
And retained tasks use sequential IDs `TASK-NNN-<sha7>-sK` (`NNN` incremented monotonically per written task, `sK` indexing slices `1..K` from that parent), write `test_cmd.txt` when resolved, and set `task_origin: "sliced_commit"`, `commit_sha: <full_parent_sha>`, `parent_commit: <full_parent_sha>`, `slicer_model: "<tool>:<model>"`, `prompt_source: "sliced"`, `prompt_synthesizer: "<tool>:<model>"`, and `verified: true`.
```

#### Scenario 3.2: Bounded retry and fail-closed rejection on broken or oversized slices
```gherkin
Given a parent commit slice attempt whose reconstructed patch fails Go/Python compilation or fails `verify_oracle` on attempt 1
When `CommitSlicer` retries with the verification stderr/error feedback up to `max_attempts` (default `2`)
Then attempt 2 either passes fail-on-base + pass-on-oracle + tier check, or the slice is discarded and counted in `slice_failures`
And if a candidate slice still grades as `"Hard"` when only `Easy`/`Medium` quota slots are open in shortfall mode, it is rejected rather than exceeding the Hard cap.
```

#### Scenario 3.3: `--no-slice`, `--dry-run`, and missing/timed-out slicer CLI behavior
```gherkin
Given `--no-slice` or `--dry-run` is passed to `swe-ai-bench mine-tasks`
Then zero slicer adapter calls are executed (strictly deterministic, zero LLM cost) and any quota shortfall is reported directly
Given default slicing runs during `mine-tasks` on a machine without an installed or authenticated slicer CLI (exit 127, non-zero, or timeout)
Then `mine-tasks` logs an explicit warning (`slicer_warnings`), preserves already-mined tasks and accurate `difficulty_shortfalls`, and exits 0 (non-fatal)
Whereas invoking standalone `swe-ai-bench slice-tasks --repo <repo> --commit <sha> --output <out>` when the slicer CLI is missing, invalid, or produces 0 verified slices (excluding `--dry-run`) exits with non-zero code `1` (or `2` on invalid input/ref).
```

---

### Story 4: Effort-Aligned Per-Task Timeouts (`--timeout auto`) & Legacy Compatibility
**As a** benchmark engineer evaluating models across mixed-difficulty tasks  
**I want** tasks to store `recommended_timeout_seconds` (`Easy: 300s`, `Medium: 600s`, `Hard: 900s`) and `swe-ai-bench run --timeout auto` to schedule each task's timeout proportionally  
**So that** harder challenges have headroom to complete without loosening budgets on easy tasks.

#### Scenario 4.1: `--timeout auto` precedence and `content_hash` determinism
```gherkin
Given `TASK-001` (`difficulty: "Easy"`, `recommended_timeout_seconds: 300`), `TASK-002` (`difficulty: "Hard"`, `recommended_timeout_seconds: 900`), and a legacy task `TASK-000` with no `meta.json`
And a matrix entry `m_default` with `timeout_seconds=None` alongside `m_override` with `timeout_seconds=450`
When `swe-ai-bench run --timeout auto` executes all pairs
Then effective execution timeouts resolve in strict precedence order:
  | Config | Task | Resolved Timeout | Source |
  | m_override | TASK-001 | 450s | MatrixEntry.timeout_seconds |
  | m_default | TASK-001 | 300s | TaskSpec.recommended_timeout_seconds |
  | m_default | TASK-002 | 900s | TaskSpec.recommended_timeout_seconds |
  | m_default | TASK-000 | 600s | Default fallback |
And `BenchmarkOrchestrator._compute_run_content_hash()`, `evaluate_single_run()`, `run_all._execute_job()` (for `LIVE_STATUS.md`), and `_compute_baseline_for_task()` enforce the resolved per-task/per-pair `effective_timeout`, ensuring execution deadlines match `--timeout auto` and mismatched cached slots invalidate cleanly.
```

#### Scenario 4.2: Invalid `--timeout` string fails fast with exit code 2
```gherkin
Given `swe-ai-bench run` CLI invocation
When the operator passes `--timeout fast`, `--timeout 0`, or `--timeout 90000`
Then the CLI prints an explicit error to stderr and exits with code 2 before creating sandboxes or invoking agents.
```

---

### Story 5: Slicer Security, Anti-Contamination, and Path-Safety Boundaries
**As a** security-conscious benchmark maintainer  
**I want** LLM-assisted slicing to run inside an isolated empty directory without host config/history access and enforce strict commit-line provenance  
**So that** slices cannot inject fabricated code, fabricate passing tests, escape worktree paths, or leak host files.

#### Scenario 5.1: Isolation and strict path/hunk-index validation reject adversarial or hallucinated slicer output
```gherkin
Given `CommitSlicer` constructs an isolated empty temporary directory (`tempfile.TemporaryDirectory`) with `IsolatedGlobalAgentEnv` (sharing `sandbox.py` global-config isolation + `empty_mcp_config_path`, `sandbox_isolation="full"`, and `isolate_global_config=True` across `agy`, `claude`, and `codex`)
And never grants `--repo` git history past `parent_commit` or host working directories to the slicer worktree
When a slicer LLM response emits any of:
  - a path containing `..`, leading `/`, or not present in the parent commit's changed files,
  - an out-of-range hunk ID (`H99` / `T99`) or out-of-range/duplicate hunk line index,
  - a line range or patch violating strict per-file `(op, line_text)` multiset subset membership against the parent commit diff, or
  - a `prompt_md` failing `verify_synthesized_prompt` (such as referencing `test_patch` filenames or missing required test contract symbols/flags/literals),
Then the slicer rejects that candidate before writing task artifacts to `--output`, records the structured rejection reason, and leaves destination directories untouched.
```

---

## 3. Architecture & Interface Contracts

### 3.1 System Architecture Diagram (Mermaid)

```mermaid
flowchart LR
    CLI["cli.py: mine-tasks / slice-tasks / run"] -->|"Validate & dispatch"| Miner["miner.py: GitTaskMiner & TaskLoader"]
    CLI -->|"Direct slice request"| Slicer["slicer.py: CommitSlicer"]
    CLI -->|"Matrix + --timeout auto"| Runner["runner.py: BenchmarkOrchestrator"]

    subgraph RepoBoundary["Target Git Repository (Read-Only History <= Commit)"]
        GitRepo[("Target .git Repo")]
    end

    Miner -->|"git log & diff --no-renames"| GitRepo
    Miner -->|"Lang factor + effort_score + quotas"| Pool["Candidate Pool & Shortfall Check"]
    Pool -->|"Shortfall > 0 and not --no-slice"| Slicer

    subgraph IsolatedSlicer["Isolated Slicer Trust Boundary"]
        EmptyDir["Empty Temp Dir + IsolatedGlobalAgentEnv (sandbox_isolation=full)"] -->|"Structured Hunk/Test Index + JSON Contract"| AgentCLI["External CLI Agent"]
    end

    Slicer -->|"Index H1..Hk / T1..Tm"| IsolatedSlicer
    AgentCLI -->|"JSON src_selections + test_selections + prompt_md"| Validator["Subset, Path & Anti-Leakage Gate (refiner.py)"]
    Validator -->|"Valid commit line indices"| Worktree["sandbox.py: WorktreeSandbox (Detached base_commit)"]
    Worktree -->|"Apply lines -> git diff -> base FAIL + oracle PASS"| Catalog[("Task Output Dir: base_commit, diffs, prompt.md, meta.json v1.7.0")]

    Miner -->|"Direct full-commit tasks"| Catalog
    Catalog -->|"TaskLoader reads recommended_timeout_seconds"| Runner
```

### 3.2 Sequence Diagram for Complex Flows (Mermaid)

```mermaid
sequenceDiagram
    autonumber
    actor Op as Operator (CLI)
    participant Miner as GitTaskMiner
    participant Slicer as CommitSlicer
    participant Agent as Isolated CLI Agent
    participant Sandbox as WorktreeSandbox
    participant Gate as refiner.verify_synthesized_prompt
    participant Disk as Task Output Dir

    Op->>Miner: mine-tasks --max-tasks 5 (mix=30,50,20)
    Miner->>Miner: Static gates (min 5L, max 250 eff.L, max 6f, max 24h, max 1000 test+)
    Miner->>Miner: Grade effort_score to Easy/Medium/Hard and allocate quotas (1, 3, 1)
    Miner->>Miner: Select and verify non-sliced tasks, then compute shortfalls
    alt Shortfall == 0 or --no-slice or --dry-run
        Miner->>Disk: Write selected tasks + 20-key meta.json
        Miner-->>Op: MiningSummary (with any shortfall warning)
    else Unmet Easy/Medium shortfall
        Miner->>Slicer: Slice eligible oversized/multi-concern commits for missing tiers
        Slicer->>Slicer: Deterministically index source hunks H1..Hk and test hunks T1..Tm
        loop Up to slice_max_attempts (default 2)
            Slicer->>Agent: Prompt with hunk index and target difficulty (empty tmp dir, IsolatedGlobalAgentEnv, sandbox_isolation=full)
            alt Agent missing / timeout / exit != 0
                Slicer-->>Miner: Record slicer warning and fall back to strict shortfall
            else Valid JSON received
                Slicer->>Sandbox: Unwrap envelope, validate hunk/line indices, apply lines, git add -N, git diff
                Slicer->>Slicer: Assert strict (op, line_text) subset and target tier bounds
                Slicer->>Sandbox: Apply slice test_patch (must FAIL) then slice ground_truth (must PASS)
                alt Sandbox verification passes
                    Slicer->>Gate: Verify 6-section prompt_md (no test-file leaks + contract coverage)
                    Gate-->>Slicer: PASS
                else Compile/test failure or gate violation
                    Slicer->>Slicer: Attach stderr/violation feedback for retry
                end
            end
        end
        Slicer-->>Miner: Verified Easy/Medium SliceResults (with provenance)
        Miner->>Disk: Write direct + sliced tasks (TASK-NNN-sha7-sK)
        Miner-->>Op: MiningSummary (counts, shortfalls, slicer stats)
    end
```

### 3.3 Data Models & Schemas

#### A. Updated `meta.json` Schema (`v1.7.0` — `20` keys)

Backward compatibility rule: newly mined and sliced task folders write all 20 keys below; `TaskLoader.load_tasks()` treats all 6 new keys as optional when reading legacy (`14`-key or partial) task folders. On read, `TaskLoader.load_tasks()` validates `recommended_timeout_seconds` with strict `not isinstance(val, bool) and isinstance(val, int) and 1 <= val <= 86400` (falling back to `None` otherwise) and `effort_score` with strict `not isinstance(val, bool) and isinstance(val, int) and 0 <= val <= 100` (falling back to `0` otherwise). For sliced tasks (`task_origin == "sliced_commit"`), `commit_sha` equals `parent_commit` (the full 40-char parent commit SHA) so `_scan_existing_tasks` and `--overwrite` recognize sliced parents, `short_id` is `f"TASK-{idx:03d}"` (strictly monotonic per written task), `verified` is `True`, `prompt_source` is `"sliced"`, and `prompt_synthesizer` is `f"{tool}:{model}"`.

```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "title": "TaskMetaV170",
  "type": "object",
  "properties": {
    "short_id": { "type": "string" },
    "title": { "type": "string" },
    "difficulty": { "type": "string", "enum": ["Easy", "Medium", "Hard"] },
    "effort_score": { "type": "integer", "minimum": 0, "maximum": 100 },
    "effective_src_lines": { "type": "integer", "minimum": 0 },
    "recommended_timeout_seconds": { "type": "integer", "minimum": 60, "maximum": 86400 },
    "summary": { "type": "string" },
    "criteria": { "type": "string" },
    "files": { "type": "string" },
    "category": { "type": "string", "enum": ["bugfix", "feature", "refactor", "other"] },
    "commit_sha": { "type": "string" },
    "verified": { "type": "boolean" },
    "warnings": { "type": "array", "items": { "type": "string" } },
    "prompt_quality": { "type": "string", "enum": ["ready", "needs_review"] },
    "prompt_gaps": { "type": "array", "items": { "type": "string" } },
    "prompt_source": { "type": "string" },
    "prompt_synthesizer": { "type": ["string", "null"] },
    "task_origin": { "type": "string", "enum": ["commit", "sliced_commit"] },
    "parent_commit": { "type": ["string", "null"] },
    "slicer_model": { "type": ["string", "null"] }
  },
  "required": [
    "short_id", "title", "difficulty", "effort_score", "effective_src_lines",
    "recommended_timeout_seconds", "summary", "criteria", "files", "category",
    "commit_sha", "verified", "warnings", "prompt_quality", "prompt_gaps",
    "prompt_source", "prompt_synthesizer", "task_origin", "parent_commit", "slicer_model"
  ],
  "additionalProperties": false
}
```

#### B. Structured LLM Slicer Response Schema

```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "title": "CommitSlicePlan",
  "type": "object",
  "properties": {
    "slices": {
      "type": "array",
      "minItems": 1,
      "items": {
        "type": "object",
        "properties": {
          "slice_id": { "type": "string", "pattern": "^[a-z0-9_-]{1,32}$" },
          "title": { "type": "string", "minLength": 5, "maxLength": 120 },
          "category": { "type": "string", "enum": ["bugfix", "feature", "refactor"] },
          "target_difficulty": { "type": "string", "enum": ["Easy", "Medium"] },
          "src_selections": {
            "type": "array",
            "minItems": 1,
            "items": {
              "type": "object",
              "properties": {
                "hunk_id": { "type": "string", "pattern": "^H[0-9]+$" },
                "line_indices": {
                  "type": ["array", "null"],
                  "items": { "type": "integer", "minimum": 1 }
                }
              },
              "required": ["hunk_id"],
              "additionalProperties": false
            }
          },
          "test_selections": {
            "type": "array",
            "minItems": 1,
            "items": {
              "type": "object",
              "properties": {
                "hunk_id": { "type": "string", "pattern": "^T[0-9]+$" },
                "line_indices": {
                  "type": ["array", "null"],
                  "items": { "type": "integer", "minimum": 1 }
                }
              },
              "required": ["hunk_id"],
              "additionalProperties": false
            }
          },
          "prompt_md": { "type": "string", "minLength": 200 }
        },
        "required": ["slice_id", "title", "category", "target_difficulty", "src_selections", "test_selections", "prompt_md"],
        "additionalProperties": false
      }
    }
  },
  "required": ["slices"],
  "additionalProperties": false
}
```

Note on `line_indices`: omitting or setting `"line_indices": null` selects all changed lines in that indexed hunk (`H_i` or `T_i`). Providing explicit `1`-based indices selects only those specific changed (`+` / `-`) lines inside a shared hunk while keeping surrounding hunk context untouched.

#### C. Python Model & Config Contracts

1. **`src/swe_ai_bench/models.py` (`TaskSpec` additive defaults)**:
   - `difficulty: str = "Medium"`
   - `effort_score: int = 0`
   - `recommended_timeout_seconds: int | None = None`
   - `task_origin: str = "commit"`
   - `parent_commit: str | None = None`
   - `slicer_model: str | None = None`

2. **`src/swe_ai_bench/miner.py`**:
   - New constants:
     - `DEFAULT_DIFFICULTY_MIX: tuple[int, int, int] = (30, 50, 20)`
     - `DIFFICULTY_TIERS: tuple[str, str, str] = ("Easy", "Medium", "Hard")`
     - `DIFFICULTY_TIMEOUT_SECONDS: dict[str, int] = {"Easy": 300, "Medium": 600, "Hard": 900}`
     - `_LANGUAGE_VERBOSITY_FACTOR: dict[str, float]` (`1.0` for `python`, `ruby`, `javascript`, `shell`, `php`; `1.3` for `go`, `typescript`, `rust`, `java`, `kotlin`, `cpp`, `csharp`, `scala`, `swift`; fallback `1.0`)
   - `MineConfig` updated defaults & additive fields:
     - Updated defaults: `min_src_lines: int = 5`, `max_src_lines: int = 250`, `max_src_files: int = 6`
     - New fields:
       - `max_hunks: int = 24`
       - `max_test_added_lines: int = 1000`
       - `difficulty_mix: tuple[int, int, int] | None = DEFAULT_DIFFICULTY_MIX`
       - `slice_on_shortfall: bool = True`
       - `slice_tool: str = DEFAULT_SLICE_TOOL` (`"antigravity"`)
       - `slice_model: str = DEFAULT_SLICE_MODEL` (`"gemini-4-neon-high"`)
       - `slice_command_template: str | None = None`
       - `slice_timeout_seconds: int = 180`
       - `slice_max_attempts: int = 2`
       - `slice_max_parents: int = 3`
   - `MinedCandidateSummary` additive defaulted fields:
     - `effort_score: int = 0`
     - `effective_src_lines: int = 0`
     - `recommended_timeout_seconds: int = 600`
     - `task_origin: str = "commit"`
     - `parent_commit: str | None = None`
     - `slicer_model: str | None = None`
   - `MiningSummary` additive defaulted fields:
     - `difficulty_quotas: dict[str, int] | None = None`
     - `difficulty_shortfalls: dict[str, int] = field(default_factory=dict)`
     - `sliced_task_count: int = 0`
     - `slicer_warnings: list[str] = field(default_factory=list)`

3. **`src/swe_ai_bench/slicer.py` (New Module)**:
   - `@dataclass(frozen=True) class IndexedHunk`: `hunk_id: str`, `file_path: str`, `is_test: bool`, `old_start: int`, `new_start: int`, `header: str`, `changed_lines: tuple[tuple[int, str, str], ...]` (`line_idx`, `op`, `text`), `raw_patch_lines: tuple[str, ...]`.
   - `@dataclass(frozen=True) class SliceConfig`: `tool: str = "antigravity"`, `model: str = "gemini-4-neon-high"`, `command_template: str | None = None`, `env: dict[str, str] = field(default_factory=dict)`, `timeout_seconds: int = 180`, `max_attempts: int = 2`, `max_slices_per_commit: int = 3`, `target_difficulties: tuple[str, ...] = ("Easy", "Medium")`, `verify_cmd: tuple[str, ...] | None = None`, `verify_timeout: int = 120`, `dry_run: bool = False`, `overwrite: bool = False`, `min_src_lines: int = 5`, `max_src_lines: int = 120`, `max_src_files: int = 4`, `max_hunks: int = 14`, `max_test_added_lines: int = 1000`.
   - `@dataclass(frozen=True) class VerifiedSlice`: `slice_id: str`, `title: str`, `category: str`, `difficulty: str`, `effort_score: int`, `effective_src_lines: int`, `recommended_timeout_seconds: int`, `src_files: tuple[str, ...]`, `test_code_files: tuple[str, ...]`, `src_lines: int`, `hunk_count: int`, `test_added_lines: int`, `src_diff: str`, `test_diff: str`, `prompt_md: str`, `parent_sha: str`, `parent_parent_sha: str`, `test_cmd: tuple[str, ...] | None`, `slicer_model: str`.
   - `@dataclass class SliceSummary`: `parent_commit: str`, `slices: list[VerifiedSlice]`, `rejected_reasons: dict[str, int]`, `warnings: list[str]`.
   - `class CommitSlicer`: `index_commit_hunks(commit_sha: str) -> tuple[str, list[IndexedHunk], list[IndexedHunk]]`, `slice_commit(commit_sha: str, output_dir: Path | None, config: SliceConfig) -> SliceSummary`.

---

### 3.4 CLI, Python API, & Exact Algorithm Contracts

#### 1. Language-Normalized Effective Source Lines & `effort_score`
- For each production source file `p` in `src_files` with changed line count `lines(p)` (`+` and `-` non-header diff lines):
  - `factor(p) = _LANGUAGE_VERBOSITY_FACTOR.get(_language_for_path(p) or "", 1.0)`
  - `effective_src_lines = max(1, round(sum(lines(p) / factor(p) for p in src_files)))` when `src_lines > 0`
- `hunk_count = sum(1 for ln in src_diff.splitlines() if ln.startswith("@@ "))`
- `distinct_dirs = len({str(Path(p).parent) for p in src_files})`
- `n_files = len(src_files)`
- **Exact `effort_score` formula** (`0..100` integer):
  ```python
  effort_score = int(
      round(
          min(
              100.0,
              (
                  0.45 * min(1.5, effective_src_lines / 120.0)
                  + 0.25 * min(1.5, max(0, n_files - 1) / 3.0)
                  + 0.20 * min(1.5, max(0, hunk_count - 1) / 13.0)
                  + 0.10 * min(1.5, max(0, distinct_dirs - 1) / 2.0)
              )
              * 100.0,
          )
      )
  )
  ```
- **Static Envelope Rejection (`size_bounds` gate)**:
  - Reject when ANY holds:
    - `raw_src_lines < config.min_src_lines` (default `5`)
    - `effective_src_lines > config.max_src_lines` (default `250`)
    - `n_files > config.max_src_files` (default `6`)
    - `hunk_count > config.max_hunks` (default `24`)
    - `test_added_lines > config.max_test_added_lines` (default `1000`, checked at Gate 12 alongside `min_test_added_lines`: `test_added_lines < config.min_test_added_lines` increments `no_test_additions`, while `test_added_lines > config.max_test_added_lines` increments `size_bounds`).
- **Deterministic Tier Boundaries**:
  - `Easy` (`300s`): `effort_score <= 30 and effective_src_lines <= 45 and n_files <= 2 and hunk_count <= 5`
  - `Medium` (`600s`): not `Easy` and `effort_score <= 70 and effective_src_lines <= 120 and n_files <= 4 and hunk_count <= 14`
  - `Hard` (`900s`): all remaining commits passing `size_bounds`.
  - `_grade_difficulty_and_effort(src_lines: int, src_files: list[str], src_diff: str) -> tuple[str, int, int, int]` returns `(difficulty, effort_score, effective_src_lines, recommended_timeout_seconds)`. When `src_diff` is empty (such as synthetic unit-test calls), per-file line weighting falls back to `src_lines` divided by `_LANGUAGE_VERBOSITY_FACTOR` of `src_files[0]` (or mean factor across `src_files`), with `hunk_count = 1`.

#### 2. Difficulty Quota Allocation & Stratified Balanced Selection (`compute_difficulty_quotas`)
- When `max_tasks <= 3` or `strategy != "balanced"` or `difficulty_mix is None`: return `None` (no difficulty quota cap; existing category round-robin applies).
- When `max_tasks > 3` and `strategy == "balanced"` and `difficulty_mix = (pct_e, pct_m, pct_h)` (validated: 3 non-bool integers `>= 0`, `pct_e + pct_m + pct_h == 100`):
  1. Compute exact shares `raw_d = max_tasks * pct_d / 100.0`, initial integer `base_d = math.floor(raw_d)`, and `hard_cap = max_tasks if (pct_e == 0 and pct_m == 0) else min(max_tasks, math.floor(raw_h) + (1 if (pct_h > 0 and (raw_h - math.floor(raw_h)) >= 0.5) else 0))`. During remainder distribution, `Hard` cannot exceed `hard_cap` unless `Easy` and `Medium` share allocations cannot consume the remaining slots (`pct_e == 0 and pct_m == 0`).
  2. Precise Largest Remainder allocation across `("Medium", "Easy", "Hard")`:
     - Distribute remaining `max_tasks - sum(base_d)` slots to highest fractional remainder `(raw_d - floor(raw_d))`, filtering out `"Hard"` once `allocated["Hard"] == hard_cap` (unless both `pct_e == 0 and pct_m == 0`), and breaking equal remainders strictly in order `Medium > Easy > Hard`. (For example, `(33, 33, 34)` at `N=4` has `hard_cap = 1`, yielding `(1, 2, 1)` rather than `50% Hard`.)
  - Concrete resulting allocations for default `(30, 50, 20)`:
    | `N` | Raw `(E, M, H)` | Allocated `(Easy, Medium, Hard)` | `Hard %` |
    | :--- | :--- | :--- | :---: |
    | `4` | `(1.2, 2.0, 0.8)` | `(1, 2, 1)` | `25%` (`0.8` remainder `>= 0.5 -> 1`) |
    | `5` | `(1.5, 2.5, 1.0)` | `(1, 3, 1)` | `20.0%` |
    | `6` | `(1.8, 3.0, 1.2)` | `(2, 3, 1)` | `16.7%` |
    | `7` | `(2.1, 3.5, 1.4)` | `(2, 4, 1)` | `14.3%` |
    | `8` | `(2.4, 4.0, 1.6)` | `(2, 4, 2)` | `25.0%` (`0.6 >= 0.5 -> hard_cap=2`) |
    | `10` | `(3.0, 5.0, 2.0)` | `(3, 5, 2)` | `20.0%` |
- **Two-Stage Stratified Selection + Strict Shortfall Cap**:
  - Within each target tier `t in ("Easy", "Medium", "Hard")`, select up to `quotas[t]` verified candidates using category round-robin (`bugfix`, `feature`, `refactor`, `other`), disjoint `src_files` preference first, unseen parent dir, `quality_score`, and recency (`commit_ts`, `-scan_order`).
  - If a tier `t` falls short of `quotas[t]`:
    - **If `t in ("Easy", "Medium")` and `config.slice_on_shortfall` and `not config.dry_run`**: scan parent commits using the same non-size miner static gates (`1–10` and `12`: root check, not already mined/selected, non-noise unless `include_noise_commits`, non-binary/submodule, `allow_manifest_changes`, has source + test code, `include_paths`/`exclude_paths`/`languages`/`allow_mixed_stacks`, `test_added_lines >= min_test_added_lines`, respecting `rev_range`/`since`/`until`/`history_mode`) within sliceable parent bounds `raw_src_lines` in `[60, 1200]` and (`src_lines > config.max_src_lines` or `hunk_count >= 2` or `len(src_files) >= 2`). Invoke `CommitSlicer` on up to `config.slice_max_parents` eligible parents (ordered by `quality_score` desc, recency desc) to generate verified `Easy`/`Medium` slices until unmet `Easy`/`Medium` quotas reach `0` or parents exhaust. Standalone `slice-tasks --commit` likewise rejects root commits, binary/empty diffs, and commits lacking both production source and test code changes with exit `1`/`2`.
    - **Strict Non-Backfill Invariant**: Remaining unmet `Easy` or `Medium` slots are **never** filled with extra `Hard` tasks (nor are unmet `Easy` slots silently shifted to `Hard`). Any remaining deficit is recorded in `summary.difficulty_shortfalls[t]`.

#### 3. Deterministic Patch Assembly & Verification in `CommitSlicer`
- **Hunk Indexing (`index_commit_hunks`)**:
  - Inspects `git diff --no-renames <parent_sha> <commit_sha>` split by `classify_changed_path` into production source hunks `H1..Hk` and test hunks `T1..Tm` (ignoring noise/manifest/submodule commits). Every changed (`+`/`-`) line within a hunk gets a 1-based local `line_idx`.
- **LLM Semantic Grouping Prompt & Shared Config Isolation**:
  - Extract the global-config isolation provisioning from `WorktreeSandbox._provision_isolated_global` / `agent_env` (`src/swe_ai_bench/sandbox.py`) into a reusable context manager `IsolatedGlobalAgentEnv(base_env, tool=...)` (used by both `WorktreeSandbox` and `CommitSlicer`) that creates an isolated `0o700` temp root, copies non-symlink `0o600` allowlisted auth (`agy`/`codex`), creates `empty_mcp_config_path`, symlinks macOS `Library/Keychains` with safe pre-`rmtree` unlink, and provides clean `HOME`/`XDG_CONFIG_HOME`/`ANTIGRAVITY_BRAIN_DIR`/`CODEX_HOME`.
  - `CommitSlicer` executes `adapters.create_adapter(MatrixEntry(tool=cfg.tool, model=cfg.model, command_template=cfg.command_template, env=cfg.env))` inside a fresh empty `tempfile.TemporaryDirectory` (`worktree_path`) via `IsolatedGlobalAgentEnv`, passing `extra_env`, `isolate_global_config=True`, `sandbox_isolation="full"`, and `mcp_config_path=iso.empty_mcp_config_path` — isolating host rules, skills, hooks, and MCP servers across all three adapters (`agy`, `claude`, `codex`) while exposing zero target-repo git history.
  - Extracts the `CommitSlicePlan` JSON payload by first checking `stdout` (stripped of optional Markdown code fences) for a direct `CommitSlicePlan` JSON object (`"slices"` in root dict or dict-valued `"result"` / `"response"` / `"output"` / `"content"` envelope), falling back to `refiner.extract_synthesized_markdown(stdout, transcript_path=...)` (plus fence stripping) for text-valued CLI/transcript envelopes before validating against the `CommitSlicePlan` schema (rejecting duplicate `(hunk_id, line_indices)` references, unknown paths, or path traversal).
- **Deterministic Patch Reconstruction**:
  - Opens a clean `WorktreeSandbox(repo_path, parent_sha, isolation="none")`.
  - Applies ONLY the validated selected hunk/line subsets directly onto the parent commit files inside the worktree, runs `git add -N -- <selected_src_and_test_files>` so newly created (`A`) files are tracked in diffs, and executes `git diff --no-renames -- <selected_src_files>` -> `slice_src_diff` and `git diff --no-renames -- <selected_test_files>` -> `slice_test_diff`. Zero LLM-written unified diff headers or fabricated lines can enter the diffs.
- **4 Mandatory Verification Gates on Each Candidate Slice**:
  1. **Strict Line-Subset Gate**: Per changed file in `slice_src_diff` and `slice_test_diff`, build `Counter[(op, text)]` over individual non-header `+` and `-` diff lines and assert every count is `<=` the parent commit diff's `Counter[(op, text)]` for that same file.
  2. **Scope & Target-Tier Gate**: Grade `(difficulty, effort_score, effective_src_lines, recommended_timeout)` via `_grade_difficulty_and_effort(src_lines, slice_src_files, slice_src_diff)`; assert `difficulty in config.target_difficulties` (so shortfall slicing never emits an extra `"Hard"` task) and size passes `SliceConfig` bounds (`min_src_lines..max_src_lines`, `max_src_files`, `max_hunks`, `max_test_added_lines`).
  3. **Sandbox Fail-on-Base & Pass-on-Oracle Gate**: Using configured or `_infer_test_cmd`-derived `verify_cmd`, assert `sandbox.apply_patch(slice_test_diff)` -> test run exits `!= 0` (`verify_base_passed` rejected), then `sandbox.apply_patch(slice_src_diff)` -> test run exits `== 0` (`verify_oracle_failed` triggers retry feedback up to `max_attempts`).
  4. **Anti-Leakage Prompt Gate**: Compute `public_contracts, required_symbols = refiner.extract_public_contracts_from_diff(slice_src_diff, slice_test_diff)`, `required_flags = miner._extract_test_cli_flags(slice_test_diff)`, and `required_literals = miner._extract_test_contract_literals(slice_test_diff, slice_src_diff)` and call `refiner.verify_synthesized_prompt(prompt_md, test_diff=slice_test_diff, gt_diff=slice_src_diff, baseline_prompt=commit_subject, required_symbols=required_symbols, required_flags=required_flags, required_literals=required_literals)` — feeding `refiner._format_retry_feedback(gate)` back into the LLM retry prompt on failure.
- **Slice Task Naming & Overwrite Matching**:
  - Sequential index `TASK-NNN-<parent_sha7>-s<k>` (`NNN` strictly monotonic per written task directory across direct and sliced tasks; `k >= 1` indexing slices `1..K` from that parent). Writes `test_cmd.txt` whenever `test_cmd` is resolved.
  - Update `_TASK_MINED_SHA_RE` (`src/swe_ai_bench/miner.py`) to `re.compile(r"^TASK-(\d+)-([0-9a-fA-F]{7,40})(?:-s\d+)?$")` so `_scan_existing_tasks()` and `--overwrite` recognize and replace previously sliced folders cleanly.

#### 4. CLI Flags, Validation, & Timeout Contracts (`src/swe_ai_bench/cli.py`, `miner.py`, `runner.py`)
- **`mine-tasks`**:
  - Modified defaults: `--min-lines` (`5`), `--max-lines` (`250`), `--max-files` (`6`).
  - Added flags:
    - `--max-hunks` (`int`, default `24`, validate `>= 1`)
    - `--max-test-lines` (`int`, default `1000`, validate `>= config.min_test_added_lines`)
    - `--difficulty-mix` (`str`, default `"30,50,20"`, parsed as 3 non-negative ints summing to `100`)
    - Explicit paired flags `--slice-on-shortfall` (`dest="slice_on_shortfall"`, `action="store_true"`) and `--no-slice` (`dest="slice_on_shortfall"`, `action="store_false"`), defaulting `slice_on_shortfall=True` (do NOT use `BooleanOptionalAction` so the flag name is exact `--no-slice`)
    - `--slice-tool` (`default "antigravity"`), `--slice-model` (`default "gemini-4-neon-high"`), `--slice-command-template` (`default None`), `--slice-timeout` (`int`, default `180`, validate `1..86400`), `--slice-max-attempts` (`int`, default `2`, validate `1..5`), `--slice-max-parents` (`int`, default `3`, validate `>= 1`).
  - `validate_mine_config()` additionally enforces `max_test_added_lines >= min_test_added_lines`, `max_hunks >= 1`, `difficulty_mix` validity, `slice_timeout_seconds` in `1..86400`, `slice_max_attempts` in `1..5`, `slice_max_parents >= 1`, and validates `slice_tool` via `adapters.create_adapter(...)` when `slice_on_shortfall` is `True` (so unknown tool names fail fast `exit 2`, while valid registered tools whose binary isn't installed still warn safely during shortfall fallback).
- **New subcommand `slice-tasks`**:
  - `--repo` (`Path`, required), `--commit` (`str`, required single SHA/ref — validated non-empty, no leading `-`, no whitespace/NUL), `--output` (`Path`, default `.evals/tasks`), `--target-difficulty` (`choices=("auto", "Easy", "Medium")`, default `"auto"` -> accepts Easy or Medium), `--max-slices` (`int`, default `3`, validate `1..10`), `--tool` (`default "antigravity"`), `--model` (`default "gemini-4-neon-high"`), `--command-template` (`default None`), `--timeout` (`int`, default `180`, validate `1..86400`), `--max-attempts` (`int`, default `2`, validate `1..5`), `--verify-cmd` (`default None`), `--verify-timeout` (`int`, default `120`, validate `1..3600`), `--dry-run`, `--overwrite`. Calls `create_adapter(...)` upfront during validation (exit `2` on invalid tool/args; exit `1` on missing binary, execution error, or 0 verified non-dry-run slices).
- **`run`**:
  - `--timeout` accepts either an integer string in `[1, 86400]` (converted to `int`) or literal `"auto"` (`default="600"` parsed to `600` for backward CLI compatibility).
  - `BenchmarkOrchestrator.__init__`: accepts `timeout_seconds: int | str = 600` accepting strictly non-bool `int` in `1..86400` or exact `"auto"` (rejecting `bool` and numeric strings like `"600"` with `ValueError`); stores `self.timeout_auto: bool = (timeout_seconds == "auto")` and `self.timeout_seconds: int = 600 if self.timeout_auto else int(timeout_seconds)`.
  - `_resolve_effective_timeout(task: TaskSpec, entry: MatrixEntry) -> int`:
    1. If `entry.timeout_seconds is not None`: return `entry.timeout_seconds`.
    2. Else if `self.timeout_auto`: return `task.recommended_timeout_seconds or DIFFICULTY_TIMEOUT_SECONDS.get(task.difficulty, self.timeout_seconds)`.
    3. Else: return `self.timeout_seconds`.
  - Apply `_resolve_effective_timeout(task, entry)` consistently across ALL runner timeout sites: `_compute_run_content_hash()` (line ~219), `evaluate_single_run()` (line ~436: prompt deadline, agent timeout, `lint_cmd`, `verify` `test_cmd`), and `run_all._execute_job()` (line ~790 for `LIVE_STATUS.md`). In `_compute_baseline_for_task(task)` (line ~300), pass `timeout_seconds=(task.recommended_timeout_seconds or DIFFICULTY_TIMEOUT_SECONDS.get(task.difficulty, self.timeout_seconds))` when `self.timeout_auto` is `True` (else `self.timeout_seconds`).

#### 5. Planned Existing-Test Migrations (Bounded & Explicit)
Changing default miner floors (`min_src_lines: 1 -> 5`), bounds (`400 -> 250`, `10 -> 6`), effort grading, and `meta.json` (`14 -> 20` keys) touches these exact existing synthetic test fixtures:
- `tests/test_runner_and_report.py`:
  - `test_cli_mine_tasks_flags_summary_dry_run_and_fail_fast_exit_2` (lines `784-786`): update default assertions from `(1, 400, 10)` to `(5, 250, 6)` + assert new flags (`--max-hunks`, `--max-test-lines`, `--difficulty-mix`, `--no-slice`, `--timeout auto`).
  - `107`, `606`, `876-899` (`mine-tasks` on `<5`-line `_init_demo_git_repo`): pass `--min-lines 1` / `min_src_lines=1` or use a `>=5`-line commit.
  - Line `938` (`cli_main(["run", ...])` auto-mining with empty `--tasks-dir`, where `run` has no `--min-lines` flag): add a `>=5`-line commit in that test's local repo setup rather than enlarging `_init_demo_git_repo` globally (preserving `tests/test_matrix_hardening.py:2062` which asserts `ground_truth_lines_changed == 2`).
- `tests/test_sandbox_and_miner.py`:
  - Lines `278-325` (`test_git_task_miner_writes_meta_json_with_truncation_and_first_paragraph`): update `expected_meta_keys` (`lines 284-299`) from 14 keys to the `20`-key `v1.7.0` schema, and pass `min_src_lines=1` at line `280` (or enlarge small synthetic commits `line 263` / `_init_demo_git_repo`) so all 3 commits mine cleanly.
  - Lines `93, 115, 349`: pass `config=MineConfig(..., min_src_lines=1)` where mining `<5`-line `_init_demo_git_repo` fixtures.
- `tests/test_matrix_hardening.py`:
  - Lines `1132, 1391, 1757`: pass `config=MineConfig(max_tasks=1, min_src_lines=1)` on `2`-line `_init_demo_git_repo` runs, leaving line `2062` (`ground_truth_lines_changed == 2`) intact.
- `tests/test_miner_representative.py`:
  - `722-796` (`test_category_and_difficulty_grading_in_meta_json`): pass `min_src_lines=1`, update `hard_sha` (`line 749`) to cross `5` source files (or `>120` lines) so it grades `"Hard"` under composite `effort_score`, and update `lines 775-793` `meta.json` key-set assertion from 14 to `20` keys.
  - `931-1012` (`test_balanced_2_pass_selection_and_quality_scoring_vs_recent`): pass `min_src_lines=1, difficulty_mix=None, slice_on_shortfall=False` at line `1002` (preserving the 6-task category Pass 2 fill invariant on `Easy`-sized synthetic commits) and `min_src_lines=1` on remaining `<5`-line test commits across the suite.
- `tests/test_prompt_quality.py`: pass `--min-lines 1` in `cli_main(["mine-tasks", ...])` at line `964` and `min_src_lines=1` on any `<5`-line synthetic `MineConfig` calls (`lines 214, 511, 603, 918, 954, 1546, 1605`).

---

## 4. Alternatives Considered & Trade-Offs

1. **Deterministic File/Hunk-Cluster Commit Slicing Without LLM**:
   - *Rejected by author*: Real squash/multi-feature commits (verified in `kais` `72e3cb0`, `7b541a8`, `5b37fd4`) interleave `3–4` features inside the same core files (`internal/tui/model.go` and `internal/tui/model_test.go`), so AST/import file-clustering sees one coupled component and fails to split multi-concern commits.
2. **Naive LLM Raw Unified-Diff Generation & Synthetic Test Authoring**:
   - *Rejected by author*: Asking an LLM to write raw unified diffs leads to broken `@@` line counts (`git apply` failures), and letting an LLM invent new code or test assertions contaminates benchmark authenticity with LLM-family style bias. Hybrid hunk-indexing constrains the LLM strictly to semantic grouping + prompt synthesis while reconstructing real diffs deterministically via `git diff` and enforcing fail-on-base/pass-on-oracle verification.
3. **Silent Hard-Tier Backfill + Tight `80/200/350` `test_added_lines` Caps**:
   - *Rejected by author*: Tight `80/200/350` added-test caps punish thorough table-driven Go/Java/Rust tests (such as `kais` `ca7bb01` at `82` source lines / `515` added test lines) rather than code difficulty, and backfilling unmet `Easy`/`Medium` slots with extra `Hard` tasks silently recreates the original 80% Hard distortion instead of surfacing actionable shortfalls or slicing commits.

---

## 5. Risks, Failure Modes & Mitigations

| Risk / Failure Mode | Impact | Mitigation |
| :--- | :--- | :--- |
| Two concerns share a single diff hunk cleanly only if split by lines, risking compile breakage when split | Slice fails Go/Python build or `verify_oracle` | Support optional per-hunk 1-based `line_indices`, feed exact compiler/test stderr back on retry (`max_attempts=2`), and discard any slice failing `verify_oracle`. |
| Same-family LLM slicer style bias favors its own model family on sliced tasks | Skewed evaluation leaderboard | Reconstruct patches strictly from real commit lines (`strict subset check`), strip implementation details via `verify_synthesized_prompt`, record `slicer_model` & `parent_commit` in `meta.json`, and recommend using a neutral/strong slicer model. |
| Default `slice_on_shortfall=True` runs on an offline machine or CI runner without `agy`/`claude`/`codex` installed | `mine-tasks` crashes unexpectedly | Treat missing/unauthenticated/timed-out slicer CLI in `mine-tasks` as a non-fatal `slicer_warnings` fallback preserving strict shortfalls; provide explicit `--no-slice` for deterministic offline/CI pipelines (`slice-tasks` fails closed with exit `1`). |
| Malicious or hallucinated slicer JSON references `../` paths, unknown `hunk_id`, or fabricated code | Security escape or benchmark contamination | Validate `src_selections`/`test_selections` strictly against indexed commit `hunk_id`s and line counts inside an isolated `WorktreeSandbox`, verify strict per-file `(op, line_text)` multiset subset membership, and run inside an empty temp dir via `IsolatedGlobalAgentEnv` (`isolate_global_config=True`, `sandbox_isolation="full"`, `empty_mcp_config_path`). |
| Default `min_src_lines=5`, `max_src_lines=250`, and `20`-key `meta.json` break legacy unit tests or legacy task directories | Existing test regressions or runtime breakage | Inventory and migrate legacy 14-key / 1-line unit tests cleanly in Stage 2b, and keep `TaskLoader.load_tasks()` backward-compatible with default fallbacks for legacy task directories. |

---

## 6. Policy, Security & Quality Constraints

- [x] **Authentication & Access Control**: Slicer adapter runs inside an empty isolated directory via `IsolatedGlobalAgentEnv` (`isolate_global_config=True`, `sandbox_isolation="full"`, `empty_mcp_config_path`) with zero host skills/hooks/MCP leakage across `agy`/`claude`/`codex` and zero access to future git history beyond `parent_commit`.
- [x] **Input Validation**: Validate `--difficulty-mix`, `--max-hunks`, `--max-test-lines`, `--timeout` (`int` `1..86400` or `"auto"`), `--commit` ref safety, and strict JSON schema on slicer outputs; fail fast with exit `2` on invalid CLI args.
- [x] **PII & Logging**: Zero workstation paths, tokens, or secrets written to task artifacts (`meta.json`, `prompt.md`, diffs) or spec/report summaries.
- [x] **Performance & Quality**: `--no-slice` retains zero-LLM, deterministic mining; every slice must pass fail-on-base, pass-on-oracle, strict commit-line-subset, tier-bounds, and anti-leakage verification.

---

## 7. Adversarial Review & Sign-Off

- **Spec Gate Verdict**: [x] PASSED by `adversarial-review` (stateless Goldfish review; bounded max 2 passes; Pass 2 Churn Halt resolved and confirmed by `@cc4i`)
- **Sign-off**: [x] Approved by @cc4i on 2026-12-12 (mirrors front matter)
- **Ready for Stage 2b (Plan)**: `docs/plans/2026-12-12-fair-task-scoping-difficulty-quotas-and-commit-slicing-plan.md`
