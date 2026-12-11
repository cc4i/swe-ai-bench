---
slug: representative-task-mining
kind: spec
status: approved
approved_by: "@cc4i"
approved_on: 2026-12-10
---

# Spec: Representative Task Mining

**Linked Intent**: [`2026-12-10-representative-task-mining-intent.md`](../intent/2026-12-10-representative-task-mining-intent.md)  
**Author**: @cc4i (with Spec Architect)  
**Date**: 2026-12-10  

---

## 1. Overview & Scope
*Functional and technical requirements derived from the accepted Stage 1 intent, covering both Phase 1 (Correctness, Classification, Prompt Hygiene) and Phase 2 (History Modes, Stratified Diversity, Monorepo Scoping, Oracle Verification, and Operator UX).*

- **Summary**: Upgrade `swe-ai-bench mine-tasks` (and supporting patch-apply safety in `WorktreeSandbox` and `BenchmarkOrchestrator`) from a LIFO 100-commit file-pair scraper into a deterministic, representative benchmark task miner. Every contract decision below—file classification precedence, diff extraction, noise/size filtering, prompt generation, interface hint extraction, history modes, category/difficulty grading, balanced selection, monorepo scoping, optional worktree oracle verification, idempotent re-mining, `meta.json` schema, and CLI flags—is fixed so Stage 2b planning and Stage 3 TDD implementation proceed with zero unresolved decisions.
- **Target Users**: Benchmark operators, AI/SWE platform engineers, and repository maintainers generating reproducible SWE benchmark suites from arbitrary local Git repositories.
- **In Scope**:
  1. **3-Way File Classification & Multi-Language Test Detection**: Strictly ordered classification into `test_code`, `test_support`, `source_code`, `manifest`, and `non_code_noise` across 14 language stacks so `ground_truth.diff` contains production source code only and commits without real source code or executable test additions are rejected.
  2. **Git Diff Extraction & Sandbox/Runner Patch Safety**: Enforce `--no-renames` and `-c core.quotepath=false` on Git diffs; reject empty, mode-only, submodule (`mode 160000`), and binary diffs; fix `_extract_files_from_diff()` parsing for paths containing `/b/`, quotes, or spaces; reset deleted test targets with worktree containment validation in `WorktreeSandbox.apply_patch()`; and hard-fail `BenchmarkOrchestrator.evaluate_single_run()` when `apply_patch()` returns `False`.
  3. **Anti-Leakage Prompts & New-Symbol Interface Extraction**: Separate `%s` and `%b`, strip Git trailers, omit `## Problem Context` when body is empty (zero subject duplication), default `--prompt-hints` to `dir` (with `none` and `files` options), append explicit anti-churn scope instructions, extract newly introduced public symbol signatures referenced by `test_code` diffs (signatures only, zero implementation expressions or test assertions), and emit curation warnings.
  4. **History Modes, Noise/Size Filters & Stratified Diversity**: Expand default scan window to `500` commits (`--max-commits`, `--rev-range`, `--since`, `--until`); add `--history-mode auto|commits|merges` supporting first-parent PR merges (`merge^1..merge`); add size/noise/manifest/stack filters; classify `category` (`bugfix`, `feature`, `refactor`, `other`) and `difficulty` (`Easy`, `Medium`, `Hard`); and default to `--strategy balanced` two-pass stratified selection (with `--strategy recent` opt-in).
  5. **Monorepo Scoping, Auto `test_cmd.txt` & Optional Worktree Oracle Verification**: Add `--include-path`, `--exclude-path`, `--lang`, `--allow-mixed-stacks`, `--auto-test-cmd`, and opt-in `--verify` / `--verify-cmd` / `--verify-timeout` running `FAIL_TO_PASS` + oracle-pass validation inside `WorktreeSandbox` using a shared `run_command_in_worktree()` helper.
  6. **Idempotent Re-Mining, `--dry-run`, Enriched `meta.json`, Report Badge CSS, Docs & Python 3.14+ Floor**: Skip already-mined commit SHAs and continue `TASK-NNN` numbering unless `--overwrite` is passed; print structured candidate and rejection diagnostics on `--dry-run` and normal runs; extend `meta.json` with additive `category`, `commit_sha`, `verified`, and `warnings` fields; add `.diff-standard` fallback CSS in `report.py`; update `README.md` and `docs/FEATURE-MAP.md`; and raise the declared Python floor from `3.10+` to `3.14+` across `pyproject.toml` (`requires-python = ">=3.14"`, `[tool.ruff] target-version = "py314"`, `[tool.mypy] python_version = "3.14"`) and `README.md`.
- **Out of Scope**:
  - External LLM API calls to rewrite commit messages into synthetic problem descriptions.
  - Remote GitHub/GitLab API queries for issue or PR bodies (mining remains 100% local and offline).
  - Splitting inline unit tests embedded inside production source files (e.g., Rust `#[cfg(test)]` modules inside `src/*.rs`).
  - Parallel concurrent worktree verification during mining.
  - Modifying Dual-Angle scoring weights or adding external PyPI runtime dependencies.

---

## 2. User Stories & Acceptance Criteria (Gherkin Scenarios)

### Story 1: 3-Way File Classification, Multi-Language Test Detection & Noise Filtering
**As a** benchmark operator  
**I want** `mine-tasks` to isolate executable test files from production source code while excluding docs, plans, lockfiles, configs, and noise commits  
**So that** mined suites measure real software engineering work without skewed churn or false hallucination penalties.

#### Scenario 1.1: Non-code noise excluded from `ground_truth.diff` and docs-only commits rejected
```gherkin
Given a Git repository containing:
  - Commit A modifying "README.md", "docs/plans/plan.md", and "tests/test_cli.py" (0 source code files)
  - Commit B modifying "src/pricing.py", "docs/FEATURE-MAP.md", "uv.lock", and "tests/test_pricing.py"
When "swe-ai-bench mine-tasks --repo <repo> --output <out>" executes with default settings
Then Commit A is rejected under reason "no_source_code"
And Commit B is mined with "ground_truth.diff" containing ONLY "src/pricing.py"
And "docs/FEATURE-MAP.md" and "uv.lock" are excluded from "ground_truth.diff", "meta.json" files, and "relevant_files"
```

#### Scenario 1.2: Multi-language executable test classification vs. test documentation, fixtures, and CamelCase source files
```gherkin
Given commits touching:
  - "src/app.py" + "tests/README.md" (only Markdown inside tests/)
  - "src/ui.tsx" + "src/ui.test.tsx"
  - "pkg/auth.go" + "pkg/auth_test.go"
  - "src/main/java/Audit.java" + "src/test/java/AuditTest.java"
  - "src/parser.py" + "tests/test_parser.py" + "tests/fixtures/package.json" + "tests/fixtures/sample.txt"
When candidate classification runs
Then the "tests/README.md" commit is rejected under reason "no_test_code"
And "src/ui.test.tsx", "pkg/auth_test.go", and "src/test/java/AuditTest.java" are classified as "test_code"
And "src/main/java/Audit.java" is classified as "source_code" (not misclassified by lowercased "*it.java")
And "tests/fixtures/package.json" and "tests/fixtures/sample.txt" are classified as "test_support" (not "manifest" or "non_code_noise") and included in "test_patch.diff" alongside "tests/test_parser.py"
```

#### Scenario 1.3: Size, file-count, noise-prefix, manifest, and test-addition gates
```gherkin
Given a repository with commits for:
  - "chore(deps): bump tooling" modifying "src/a.py" and "tests/test_a.py"
  - "Revert \"feat: add cache\"" modifying "src/cache.py" and "tests/test_cache.py"
  - A mega-commit changing 500 source lines across 12 source files
  - A commit modifying "pyproject.toml", "src/a.py", and "tests/test_a.py"
  - A commit deleting a test function in "tests/test_a.py" with 0 added test code lines
When "mine-tasks" runs with default thresholds (min_src_lines=1, max_src_lines=400, max_src_files=10, min_test_added_lines=1)
Then the "chore" and "Revert" commits are rejected under "noise_commit"
And the 500-line / 12-file commit is rejected under "size_bounds"
And the "pyproject.toml" commit is rejected under "manifest_change" unless "--allow-manifest-changes" is passed (which still excludes "pyproject.toml" from "ground_truth.diff")
And the test-deletion-only commit is rejected under "no_test_additions"
```

---

### Story 2: Git Diff Integrity & Hard-Fail Patch Application
**As a** benchmark engineer  
**I want** mined patches to preserve file renames, non-ASCII paths, and valid diff hunks, and the runner to reject failed test-patch applications  
**So that** renamed or broken patches never corrupt `relevant_files` or silently produce false `Pass@1` scores.

#### Scenario 2.1: File renames, non-ASCII paths, and `/b/` path parsing
```gherkin
Given a commit that renames "src/old.py" to "src/lib/b/new.py" and renames "tests/test_old.py" to "tests/test_new.py"
And another commit touching a non-ASCII source filename "src/café.py" and "tests/test_café.py"
When "mine-tasks" extracts diffs using "--no-renames" and "-c core.quotepath=false"
Then "ground_truth.diff" includes BOTH the deletion of "src/old.py" and creation of "src/lib/b/new.py"
And "test_patch.diff" includes BOTH the deletion of "tests/test_old.py" and creation of "tests/test_new.py"
And "_extract_files_from_diff()" returns ["src/old.py", "src/lib/b/new.py"] without corrupting the "/b/" segment or reading hunk body lines
And the non-ASCII path diff extracts cleanly without octal-escape failure
```

#### Scenario 2.2: Mode-only, empty, submodule, and binary test-support diffs rejected
```gherkin
Given commits where:
  - "tests/fixtures/sample.png" (classified as "test_support") introduces a binary PNG diff alongside "tests/test_img.py"
  - "tests/test_a.py" has only a chmod mode change (0 added/deleted lines, no "@@ " hunk)
  - Any path in the commit is a submodule pointer change (mode 160000 in "git diff --raw")
When "mine-tasks" evaluates those commits
Then each commit is rejected under "binary_or_empty_diff" and no task folder is written
```

#### Scenario 2.3: Sandbox deleted-test reset with path containment and runner hard-fail on patch failure
```gherkin
Given a task whose "test_patch.diff" deletes "tests/test_legacy.py", contains an unsafe traversal target "../../outside.py", or fails to apply cleanly inside WorktreeSandbox
When an agent edits "tests/test_legacy.py" before exit
Then "WorktreeSandbox.apply_patch()" validates worktree containment on every "+++ b/" and "--- a/" path, resets valid targets inside the worktree, and returns False without unlinking anything outside the worktree on traversal headers
And if "apply_patch()" returns False, "BenchmarkOrchestrator.evaluate_single_run()" skips executing unpatched tests and records "pass_at_1: false", "tests_passed: 0", "tests_failed: 1", and "verification_exit_code: 1"
```

---

### Story 3: Anti-Leakage Prompts & New-Symbol Interface Extraction
**As a** benchmark analyst evaluating file navigation and reasoning  
**I want** mined prompts to default to subsystem-level hints, avoid duplicating subjects or Git trailers, and list newly required public symbol signatures without leaking implementations or test assertions  
**So that** Layer 2 `file_relevance_precision` stays meaningful and valid solutions do not fail from undocumented symbol names.

#### Scenario 3.1: Default directory hints, trailer stripping, empty-body omission, and scope instructions
```gherkin
Given Commit 1 with subject "fix(billing): round discount cents", body "Use nearest-cent rounding.\n\nSigned-off-by: Dev <dev@example.com>\nCo-authored-by: Bot <bot@example.com>", and source files ["src/billing/calc.py", "src/billing/rounding.py"]
And Commit 2 with single-line subject "fix(billing): handle zero price" and empty body
When "mine-tasks" generates "prompt.md" with default "--prompt-hints dir"
Then Commit 1 "# Task:" contains the subject once, "## Problem Context" contains "Use nearest-cent rounding." without Git trailers, and "## Affected Scope" lists "- `src/billing/`"
And Commit 2 "# Task:" contains its subject once and omits "## Problem Context" completely (zero subject duplication) while recording "sparse_commit_message" in "meta.json" warnings
And both prompts include "## Instructions" directing the agent to keep edits minimal and avoid modifying unrelated docs, lockfiles, or dependency manifests
```

#### Scenario 3.2: `--prompt-hints none` and `--prompt-hints files` modes
```gherkin
Given Commit 1 from Scenario 3.1
When "mine-tasks" runs with "--prompt-hints none"
Then "prompt.md" omits the affected scope/modules section completely
When "mine-tasks" runs with "--prompt-hints files"
Then "prompt.md" lists exact source file paths under "## Affected Modules"
```

#### Scenario 3.3: New public symbol interface extraction without implementation or assertion leakage
```gherkin
Given a Python commit with single-line subject "feat: add cprt helper" adding "async def calculate_cprt(total_cost: float, resolved: int) -> float | None:" in "src/metrics.py" (imported in "tests/test_metrics.py")
And a TypeScript commit adding "export const applyDiscount = (p: number, pct: number): number => Math.round(p * (1 - pct / 100));" in "src/pricing.ts" (imported in "src/pricing.test.ts")
When "mine-tasks" writes "prompt.md" and "meta.json"
Then the Python "prompt.md" includes "## Expected Interface" containing "async def calculate_cprt(total_cost: float, resolved: int) -> float | None"
And the TypeScript "prompt.md" includes "## Expected Interface" containing "export const applyDiscount" with ZERO arrow-function implementation expression
And neither prompt contains function body lines or test assertion lines
And "meta.json" records "interface_inferred_from_diff" in "warnings"
```

---

### Story 4: PR Merge History, Taxonomy Grading & Balanced Stratified Selection
**As a** repository maintainer  
**I want** `mine-tasks` to discover PR merge commits, grade archetype and difficulty, and pick a balanced suite across categories, difficulties, and subsystems  
**So that** mined benchmarks represent typical engineering workloads instead of a single recent sprint.

#### Scenario 4.1: `--history-mode merges` and `auto` fallback on non-squash PR repositories
```gherkin
Given a repository where feature branch PRs are merged with "--no-ff" merge commits (subjects like "Merge pull request #42 from dev/feat-validator" or "Merge branch 'feat/validator'"), with implementation in Commit 1 ("feat: add validator") and tests in Commit 2 ("test: add validator tests")
When "mine-tasks" runs with "--history-mode merges" (or default "--history-mode auto" when non-merge commits yield fewer than max_tasks)
Then the miner scans "git log --first-parent --merges", does NOT reject the merge commit under "noise_commit", diffs "merge^1..merge", and extracts the complete PR with "base_commit.txt" set to "merge^1"
```

#### Scenario 4.2: Category classification, `Easy`/`Medium`/`Hard` difficulty grading & report badge styling
```gherkin
Given commits spanning a 1-file 6-line bugfix, a 2-file 45-line feature, and a 5-file 140-line multi-directory refactor
When "mine-tasks" writes "meta.json" for each task and "swe-ai-bench report --tasks-dir <out>" runs
Then "meta.json" sets "difficulty" to "Easy", "Medium", and "Hard" respectively and records "category", "commit_sha", "verified", and "warnings"
And "report.html" renders styled ".diff-easy", ".diff-medium", and ".diff-hard" pills (and ".diff-standard" remains styled for legacy tasks)
```

#### Scenario 4.3: Balanced stratified selection vs. `--strategy recent`
```gherkin
Given a repository with 20 valid candidates including 8 consecutive recent bugfixes in "src/auth/login.py" plus older features and refactors across "src/billing/calc.py" and "src/cli/main.py"
When "mine-tasks --max-tasks 6" runs with default "--strategy balanced"
Then the selected 6 tasks span multiple categories ("bugfix", "feature", "refactor") and multiple directories without selecting chained overlapping commits on "src/auth/login.py" while non-overlapping candidates exist
When "mine-tasks --max-tasks 6 --strategy recent" runs
Then the 6 newest valid candidates are selected in reverse chronological commit-timestamp order
```

---

### Story 5: Monorepo Scoping, Auto `test_cmd.txt` & Optional Worktree Oracle Verification
**As a** monorepo developer  
**I want** repo-root-anchored path/language scoping, automatic per-task `test_cmd.txt` inference, and opt-in worktree oracle verification  
**So that** polyglot repositories mine clean stack-isolated tasks proven to fail on base and pass on ground truth.

#### Scenario 5.1: Repo-root-anchored path/language scoping and cross-stack rejection
```gherkin
Given a polyglot repository containing:
  - Commit 1 touching "backend/api.py" and "backend/tests/test_api.py"
  - Commit 2 touching "other/backend/api.py" and "other/backend/tests/test_api.py"
  - Commit 3 touching "frontend/app.tsx" and "frontend/app.test.tsx"
  - Commit 4 touching both "backend/api.py" and "frontend/app.tsx" with tests
When "mine-tasks" runs with default settings
Then Commit 4 is rejected under "mixed_stacks" unless "--allow-mixed-stacks" is passed
When "mine-tasks --include-path backend/** --lang python --auto-test-cmd" runs
Then ONLY Commit 1 is mined (Commit 2 under "other/backend/" is rejected under "path_filter")
And "test_cmd.txt" is generated targeting Commit 1's non-deleted backend test files and populated on "TaskSpec.test_cmd"
```

#### Scenario 5.2: Opt-in `--verify` / `--verify-cmd` enforces `FAIL_TO_PASS` and oracle pass with cleanup guarantee
```gherkin
Given a repository with:
  - Commit 1 (valid): "base + test_patch" exits 1; "base + ground_truth + test_patch" exits 0
  - Commit 2 (trivial): "base + test_patch" already exits 0
  - Commit 3 (broken oracle): "base + ground_truth + test_patch" exits 1
  - Commit 4 (hanging test): test command exceeds "--verify-timeout 2"
When "mine-tasks --verify-cmd \"python3 -m unittest discover tests -v\" --verify-timeout 2" runs
Then Commit 1 is accepted with "meta.json" recording "verified: true" and "test_cmd.txt" written
And Commit 2 is rejected under "verify_base_passed"
And Commit 3 is rejected under "verify_oracle_failed"
And Commit 4 is rejected under "verify_timeout"
And all temporary worktrees are removed and the target repository working tree is untouched
```

---

### Story 6: Dry-Run Preview, Idempotent Re-Mining & Fail-Fast Input Validation
**As a** benchmark operator  
**I want** a `--dry-run` preview, non-duplicating re-mining, and fail-fast CLI validation  
**So that** I can inspect candidate quality before writing files and re-run mining without duplicating tasks or clobbering curated prompts.

#### Scenario 6.1: `--dry-run` preview prints diagnostics without disk writes (even with `--overwrite`)
```gherkin
Given a target repository and an output path "<out>"
When "swe-ai-bench mine-tasks --repo <repo> --output <out> --dry-run" (or "--dry-run --overwrite") runs
Then stdout prints the scanned commit count, selected candidate table (task_id, SHA, category, difficulty, files, LOC, verified, warnings), and non-zero rejection reason counts
And zero directories or files are created, modified, or deleted under "<out>"
And returned "TaskSpec" items set "test_patch_path = None" and "ground_truth_patch_path = None"
```

#### Scenario 6.2: Idempotent re-mining skips mined SHAs and continues task numbering
```gherkin
Given "<out>" already contains "TASK-001-<sha1>" with a manually edited "prompt.md", "TASK-002-custom-manual" (no SHA suffix), and "TASK-003-<sha2>"
When a new valid commit "<sha3>" lands and "mine-tasks --repo <repo> --output <out> --max-tasks 5" runs without "--overwrite"
Then "<sha1>" and "<sha2>" are skipped under "already_mined" and "TASK-001-<sha1>/prompt.md" and "TASK-002-custom-manual" remain untouched
And "<sha3>" is written as "TASK-004-<sha3>"
When "--overwrite" is passed (without "--dry-run")
Then previously mined SHA directories matching selected commits are replaced cleanly starting from "TASK-001" without creating duplicate directories for the same commit SHA while "TASK-002-custom-manual" is preserved
```

#### Scenario 6.3: Invalid CLI arguments fail fast with exit code 2
```gherkin
Given invalid CLI inputs such as "--max-tasks 0", "--min-lines 50 --max-lines 10", "--verify-timeout 0", "--verify-cmd \"\"", "--verify-cmd \"unterminated 'quote\"", "--rev-range --exec=id", "--rev-range \"a b\"", "--rev-range nonexistent-ref", or a "--repo" path that is not a Git repository
When "swe-ai-bench mine-tasks" runs
Then it prints a descriptive error to stderr and exits with code 2
And no directories or worktrees are created
```

#### Scenario 6.4: Python 3.14+ packaging and documentation alignment
```gherkin
Given pyproject.toml and README.md at the end of implementation
When python3 .sdlc/scripts/check_agents_md.py runs
Then pyproject.toml declares requires-python = ">=3.14", [tool.ruff] target-version = "py314", and [tool.mypy] python_version = "3.14"
And README.md badge and Requirements declare Python 3.14+
And check_agents_md.py reports Python 3.14 consistent and exits with code 0
```

---

## 3. Architecture & Interface Contracts

### 3.1 System Architecture Diagram (Mermaid)

```mermaid
flowchart LR
    CLI["CLI (cli.py)<br/>mine-tasks + validate_mine_config()"] --> Miner["GitTaskMiner (miner.py)"]

    subgraph TargetRepo["Trust Boundary: Target Git Repo (Read-Only)"]
        GitLog["git log --format=%H|%P|%ct|%s<br/>(commits / --first-parent --merges)"]
        GitRaw["git -c core.quotepath=false diff --raw --no-renames"]
        GitDiff["git -c core.quotepath=false diff --no-renames"]
        GitShow["git show (Python AST / symbol signatures)"]
    end

    Miner --> GitLog
    GitLog --> GitRaw
    GitRaw --> Classify["Ordered 7-Step Classifier &<br/>Canonical 12-Gate Static Filter"]
    Classify --> GitDiff
    GitDiff --> Interface["Prompt Builder (--prompt-hints)<br/>& Public Interface Extractor"]
    GitShow --> Interface
    Interface --> Select["Quality Scorer, Taxonomy Grader<br/>& Balanced 2-Pass Selector"]

    subgraph Sandbox["Trust Boundary: Ephemeral WorktreeSandbox (Optional --verify)"]
        WT["Detached Worktree + .venv symlink"]
        F2P["1. apply_patch(test_patch) -> run_command() MUST FAIL"]
        Oracle["2. apply_patch(ground_truth) -> run_command() MUST PASS"]
        WT --> F2P --> Oracle
    end

    Select -->|"if verify enabled"| Sandbox
    Select -->|"static mode / --dry-run"| Output["Task Catalog (bench-tasks/)<br/>base_commit.txt, prompt.md, diffs,<br/>10-key meta.json, optional test_cmd.txt"]
    Sandbox -->|"verified candidates"| Output
    Output --> Runner["TaskLoader & BenchmarkOrchestrator<br/>(runner.py hard-fail on apply_patch=False)"]
    Output --> Report["Report Generator (report.py)<br/>.diff-easy / .diff-medium / .diff-hard / .diff-standard"]
```

### 3.2 Sequence Diagram for Complex Flows (Mermaid)

```mermaid
sequenceDiagram
    autonumber
    actor User as "Benchmark Operator"
    participant CLI as "cli.py"
    participant Miner as "GitTaskMiner"
    participant Git as "Target Git Repo (Read-Only)"
    participant SB as "WorktreeSandbox (Optional)"
    participant FS as "Output Tasks Dir"

    User->>CLI: swe-ai-bench mine-tasks --repo R --output O [flags]
    CLI->>CLI: Parse flags & validate_mine_config(cfg, R) (fail-fast exit 2)
    CLI->>Miner: mine_tasks_with_summary(output_dir=O, config=cfg)
    Miner->>FS: Scan existing TASK-* dirs for mined SHAs & max_idx
    Miner->>Git: git log --format=%H|%P|%ct|%s (commits; auto falls back to merges if < max_tasks)
    loop Each commit in scan window
        Miner->>Git: git -c core.quotepath=false diff --raw --no-renames parent commit
        Miner->>Miner: Run canonical static gates (root -> already_mined -> noise -> submodule -> manifest -> src/test -> path -> stacks -> binary/hunk -> size -> test_add)
        alt Rejected
            Miner->>Miner: Increment rejection_counts[reason]
        else Static candidate valid
            Miner->>Git: Extract source/test diffs + optional AST new public signatures
            Miner->>Miner: Grade category, difficulty, quality_score & warnings
        end
    end
    Miner->>Miner: Prioritize candidates (balanced 2-pass diversity OR recent by %ct)
    alt effective_verify is True
        loop Prioritized candidates until len(selected) == max_tasks
            Miner->>Miner: Resolve verify_cmd (explicit or auto-detected; reject verify_no_test_cmd if None)
            Miner->>SB: __enter__(repo, base_commit)
            SB->>SB: apply_patch(test_patch) & run_command(cmd, verify_timeout)
            alt Patch fail / Timeout / Base passed (exit 0)
                SB-->>Miner: Reject (patch_check_failed / verify_timeout / verify_base_passed)
            else Base failed (FAIL_TO_PASS confirmed)
                SB->>SB: apply_patch(ground_truth) & run_command(cmd, verify_timeout)
                alt Patch fail / Timeout / Oracle failed (exit != 0)
                    SB-->>Miner: Reject (patch_check_failed / verify_timeout / verify_oracle_failed)
                else Oracle passed (exit 0)
                    SB-->>Miner: Accept (verified=True)
                end
            end
            Miner->>SB: __exit__() -> guaranteed worktree cleanup
        end
    else Static mode
        Miner->>Miner: Take top max_tasks prioritized candidates (verified=False)
    end
    alt cfg.dry_run is True
        Miner-->>CLI: Return MiningSummary (0 disk writes/deletions)
    else Write tasks
        Miner->>FS: Write TASK-NNN-<sha7>/ (base_commit, prompt, diffs, meta.json, opt test_cmd.txt)
        Miner-->>CLI: Return MiningSummary
    end
    CLI-->>User: Print suite summary table & non-zero rejection counts
```

### 3.3 Data Models & Schemas

#### 1. `MineConfig`, `MinedCandidateSummary`, and `MiningSummary` (`src/swe_ai_bench/miner.py`)
```python
@dataclass(frozen=True)
class MineConfig:
    max_tasks: int = 10
    max_commits: int = 500
    rev_range: str | None = None
    since: str | None = None
    until: str | None = None
    history_mode: str = "auto"        # "auto" | "commits" | "merges"
    strategy: str = "balanced"        # "balanced" | "recent"
    min_src_lines: int = 1
    max_src_lines: int = 400
    max_src_files: int = 10
    min_test_added_lines: int = 1
    prompt_hints: str = "dir"         # "dir" | "none" | "files"
    include_paths: tuple[str, ...] = ()
    exclude_paths: tuple[str, ...] = ()
    languages: tuple[str, ...] = ()
    allow_mixed_stacks: bool = False
    allow_manifest_changes: bool = False
    include_noise_commits: bool = False
    auto_test_cmd: bool = False
    verify: bool = False
    verify_cmd: tuple[str, ...] | None = None
    verify_timeout: int = 120
    dry_run: bool = False
    overwrite: bool = False


@dataclass(frozen=True)
class MinedCandidateSummary:
    task_id: str
    commit_sha: str
    category: str
    difficulty: str
    src_files_count: int
    src_lines: int
    test_added_lines: int
    verified: bool
    warnings: tuple[str, ...]
    meta: dict[str, Any]              # Exact 10-key MinedTaskMetaV12 dict


@dataclass
class MiningSummary:
    scanned_commits: int
    candidates_passed_static: int
    selected_tasks: list[TaskSpec]
    selected_summaries: list[MinedCandidateSummary]
    rejection_counts: dict[str, int]
```

- **Exact `validate_mine_config(config: MineConfig, repo_path: Path)` Rules**:
  - `repo_path` must be an existing directory inside a Git working tree (`git rev-parse --is-inside-work-tree` exits `0`; raise `FileNotFoundError` if path missing, `ValueError` if not a Git repo).
  - Numeric bounds: `max_tasks >= 1`, `max_commits >= 1`, `min_src_lines >= 1`, `max_src_lines >= min_src_lines`, `max_src_files >= 1`, `min_test_added_lines >= 1`, `verify_timeout >= 1`.
  - Enums: `history_mode in {"auto", "commits", "merges"}`, `strategy in {"balanced", "recent"}`, `prompt_hints in {"dir", "none", "files"}`.
  - `rev_range`: if `rev_range is not None`: strip whitespace; reject if empty, starts with `"-"`, contains any whitespace (`any(ch.isspace() for ch in rev_range)`), or contains `"\x00"`.
  - `since` / `until`: if not `None`, reject if empty after strip or contains `"\x00"` (passed to Git as single `--since=<val>` / `--until=<val>` arguments).
  - `verify_cmd`: if not `None`, reject if `len(verify_cmd) == 0` or any token is empty after strip. Programmatic `MineConfig(verify_cmd=(...))` enables verification via `effective_verify = config.verify or (config.verify_cmd is not None)`. In `cli.py`, `--verify-cmd` is parsed via `shlex.split()`; empty result or `ValueError` from unmatched quotes raises `ValueError`.
  - `languages`: normalize lowercase; reject any value not in `{"python", "typescript", "javascript", "go", "rust", "java", "kotlin", "ruby", "cpp", "csharp", "php", "swift", "scala", "shell"}`.
  - Any `git log` non-zero return (e.g., unknown `--rev-range` ref) raises `ValueError` with stderr message.
  - `cli.main()` catches `(FileNotFoundError, ValueError)`, prints `f"Error: {exc}"` to `sys.stderr`, and exits with code `2`.

- **Fixed `MiningSummary.rejection_counts` Keys**:
  `"root_commit"`, `"already_mined"`, `"noise_commit"`, `"binary_or_empty_diff"`, `"manifest_change"`, `"no_source_code"`, `"no_test_code"`, `"path_filter"`, `"mixed_stacks"`, `"size_bounds"`, `"no_test_additions"`, `"verify_no_test_cmd"`, `"patch_check_failed"`, `"verify_base_passed"`, `"verify_oracle_failed"`, `"verify_timeout"`.

#### 2. Enriched `meta.json` Schema (`MinedTaskMetaV12`)
```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "title": "MinedTaskMetaV12",
  "type": "object",
  "properties": {
    "short_id": { "type": "string", "pattern": "^TASK-[0-9]{3,}$" },
    "title": { "type": "string", "minLength": 1, "maxLength": 120 },
    "difficulty": { "type": "string", "enum": ["Easy", "Medium", "Hard"] },
    "summary": { "type": "string", "minLength": 1, "maxLength": 240 },
    "criteria": { "type": "string", "minLength": 1 },
    "files": { "type": "string", "minLength": 1 },
    "category": { "type": "string", "enum": ["bugfix", "feature", "refactor", "other"] },
    "commit_sha": { "type": "string", "pattern": "^[0-9a-f]{7,40}$" },
    "verified": { "type": "boolean" },
    "warnings": {
      "type": "array",
      "items": { "type": "string" }
    }
  },
  "required": [
    "short_id", "title", "difficulty", "summary", "criteria", "files",
    "category", "commit_sha", "verified", "warnings"
  ],
  "additionalProperties": false
}
```
- `_build_mined_meta(idx, task_id, subject, body_msg, src_files, test_files, *, difficulty="Medium", category="other", commit_sha="", verified=False, warnings=None)` contract:
  - `title`: `" ".join(subject.split())` (fallback `task_id`), truncated to `120` chars via `[:117] + "..."`.
  - `summary`: split `body_msg.splitlines()`; if the first non-empty line equals `subject.strip()`, skip that line (preserving compatibility with callers passing `%B` as well as `%b`), then collect the first consecutive non-empty paragraph, collapse whitespace, fallback to `title`, and truncate to `240` chars via `[:237] + "..."`.
  - `criteria`: built from `test_code` files only (`f"Pass tests in {', '.join(test_files[:3])}{' (+more)' if len(test_files) > 3 else ''} (exit code 0, 0 regressions)."`).
  - `files`: built from `source_code` files only (`", ".join(src_files[:5]) + (" (+more)" if len(src_files) > 5 else "")`).
  - `report.py`'s `load_task_catalog()` continues reading `_META_STRING_KEYS = {"short_id", "title", "difficulty", "summary", "criteria", "files"}` and ignores extra keys cleanly; legacy 6-key `meta.json` files continue loading identically.

### 3.4 Exact Deterministic Classification, Grading, Extraction & CLI Contracts

#### 3.4.1 Ordered 7-Step File Classification (`classify_changed_path(file_path: str)`)
Normalize backslashes to `/`, strip leading `./`, keep original-case `basename = parts[-1]`, and compute lowercase `parts_lower` and `base_lower`. Evaluate in **exact top-to-bottom order**:

1. **Non-code directories (`"non_code_noise"`)**: If any directory segment in `parts_lower[:-1]` is in `{"docs", "doc", ".github", ".gitlab", ".circleci", ".vscode", ".idea", ".sdlc", ".agents", ".claude", "node_modules", "dist", "build", "vendor", "__pycache__", ".venv", "examples"}` -> `"non_code_noise"`.
2. **Executable test code (`"test_code"`)**: Must have a recognized extension in `_SOURCE_EXT_TO_LANG` (`.py`/`.pyi` -> `python`; `.ts`/`.tsx`/`.mts`/`.cts` -> `typescript`; `.js`/`.jsx`/`.mjs`/`.cjs` -> `javascript`; `.go` -> `go`; `.rs` -> `rust`; `.java` -> `java`; `.kt`/`.kts` -> `kotlin`; `.rb` -> `ruby`; `.c`/`.cc`/`.cpp`/`.cxx`/`.h`/`.hh`/`.hpp` -> `cpp`; `.cs` -> `csharp`; `.php` -> `php`; `.swift` -> `swift`; `.scala` -> `scala`; `.sh`/`.bash`/`.zsh` -> `shell`) AND satisfy any of:
   - Directory segment in `parts_lower[:-1]` is in `{"test", "tests", "__tests__", "spec", "specs", "e2e"}`, OR `"src/test/"` in `norm_lower`, OR any directory segment ends with `".tests"`.
   - Case-insensitive filename match on `base_lower`: `test_*.py`, `*_test.py`, `conftest.py`, `*.test.{ts,tsx,js,jsx,mjs,cjs}`, `*.spec.{ts,tsx,js,jsx,mjs,cjs}`, `*_test.go`, `*_test.rs`, `*_spec.rb`, `*_test.rb`, `*_test.{cc,cpp,cxx}`, `*_unittest.{cc,cpp}`, `test_*.{c,cc,cpp}`.
   - **Case-sensitive** filename match on original-case `basename`: `*Test.java`, `*Tests.java`, `*IT.java`, `*Test.kt`, `*Spec.kt`, `*Test.cs`, `*Tests.cs`, `*Test.php` (so production classes such as `Audit.java` or `Commit.java` are never misclassified).
3. **Test support fixtures (`"test_support"` vs `"non_code_noise"`)**: If any directory segment in `parts_lower[:-1]` is in `{"test", "tests", "__tests__", "spec", "specs", "e2e"}`:
   - If `base_lower.startswith("readme")` or extension in `{".md", ".mdx", ".rst", ".adoc", ".snap"}` -> `"non_code_noise"`.
   - Otherwise -> `"test_support"` (keeps fixture files such as `tests/fixtures/package.json` or `tests/fixtures/sample.txt` out of `manifest`/`non_code_noise`, and routes binary fixtures such as `tests/fixtures/sample.png` into `test_diff` so Step 10 rejects them under `"binary_or_empty_diff"`).
4. **Dependency manifests (`"manifest"`)**: If `base_lower` is in `{"pyproject.toml", "setup.py", "setup.cfg", "requirements.txt", "package.json", "cargo.toml", "go.mod", "gemfile", "pom.xml", "build.gradle", "build.gradle.kts", "composer.json"}` or matches `^requirements.*\.txt$` -> `"manifest"`.
5. **Known noise basenames & extensions (`"non_code_noise"`)**: If `base_lower` is in `{"readme", "readme.md", "readme.rst", "changelog", "changelog.md", "license", "license.md", ".gitignore", ".gitattributes", ".editorconfig", ".dockerignore", "uv.lock", "poetry.lock", "pipfile.lock", "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "cargo.lock", "go.sum", "gemfile.lock", "composer.lock", "flake.lock"}` OR suffix in `{".md", ".mdx", ".rst", ".txt", ".adoc", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".webp", ".pdf", ".zip", ".tar", ".gz", ".woff", ".woff2", ".ttf", ".eot", ".mp4", ".mp3", ".wav", ".pyc", ".pyo", ".so", ".dylib", ".dll", ".exe", ".sqlite", ".db", ".lock", ".snap", ".map"}` OR `base_lower.endswith((".min.js", ".min.css"))` -> `"non_code_noise"`.
6. **Production source code (`"source_code"`)**: If extension is in `_SOURCE_EXT_TO_LANG` -> `"source_code"`.
7. **Fallback**: `"non_code_noise"`.

- Compatibility helper `_is_test_path(file_path: str) -> bool` returns `classify_changed_path(file_path) == "test_code"`.
- Runtime stack grouping for `--allow-mixed-stacks`: `typescript` and `javascript` share stack `"js_ts"`; every other language maps to its own name.

#### 3.4.2 Canonical Static Gate Order, Git Extraction & Diff Parsing
For every scanned commit `(commit_sha, parents_str, commit_ts, subject)`, evaluate gates in this **exact order** (incrementing `rejection_counts[reason]` on first failure):

1. **`root_commit`**: `not parents_str.strip()`.
2. **`already_mined`**: `not config.overwrite` and `commit_sha[:7].lower()` in `existing_shas`.
3. **`noise_commit`**: `not config.include_noise_commits` and case-insensitive match on `subject`:
   `^(?:revert\s+"|revert:|wip\b|fixup!|squash!|amend!|(?:chore|docs|style|ci|build)(?:\([^)]*\))?!?:|bump\s+version\b|release\s+v?\d)`
   (Note: `merge\b` is intentionally excluded so `--history-mode merges` / `auto` never rejects `Merge pull request #...` or `Merge branch ...` subjects.)
4. **Raw diff & submodule check (`binary_or_empty_diff`)**: Run `git -c core.quotepath=false diff --raw --no-renames <parent> <commit>`. Each raw line has format `:<old_mode> <new_mode> <old_sha> <new_sha> <status>\t<path>`. If any entry has `old_mode == "160000"` or `new_mode == "160000"`, reject under `"binary_or_empty_diff"`. Record per-file `(status, path)` and classify every path via `classify_changed_path()`.
5. **`manifest_change`**: If any classified file is `"manifest"` and `not config.allow_manifest_changes`, reject under `"manifest_change"`. When `--allow-manifest-changes` is passed, skip this rejection while keeping manifest files excluded from `ground_truth.diff` (and record `"manifest_modified"` in `warnings`).
6. **`no_source_code`**: If `len(src_files) == 0`, reject.
7. **`no_test_code`**: If `len(test_code_files) == 0`, reject.
8. **`path_filter`**:
   - Repo-root-anchored matcher `_matches_repo_glob(path, pattern)`: normalize slashes and strip leading `./`; if `pattern` ends with `"/**"` or `"/"`, `prefix = pattern.rstrip("/*")`, match iff `path == prefix or path.startswith(prefix + "/")`; otherwise match `fnmatch.fnmatchcase(path, pattern)`.
   - Scoped files = `src_files + test_code_files + test_support_files`.
   - If `config.include_paths`: reject under `"path_filter"` unless every file in `scoped_files` matches at least one `include_paths` pattern.
   - If `config.exclude_paths`: reject under `"path_filter"` if ANY file in `scoped_files` matches any `exclude_paths` pattern.
   - If `config.languages`: reject under `"path_filter"` unless every file in `src_files` has its normalized language in `config.languages`.
9. **`mixed_stacks`**: If `not config.allow_mixed_stacks` and unique runtime stack groups across `src_files + test_code_files` has `len > 1`, reject.
10. **`binary_or_empty_diff`**: Extract:
    - `src_diff = git -c core.quotepath=false diff --no-renames <parent> <commit> -- *src_files`
    - `test_diff = git -c core.quotepath=false diff --no-renames <parent> <commit> -- *(test_code_files + test_support_files)`
    - `test_code_diff = git -c core.quotepath=false diff --no-renames <parent> <commit> -- *test_code_files`
    Reject under `"binary_or_empty_diff"` if `src_diff` or `test_diff` contains `Binary files ` or `GIT binary patch`, lacks any `@@ ` hunk header line, or `_count_diff_changed_lines(src_diff) == 0`.
11. **`size_bounds`**: Compute `src_lines = _count_diff_changed_lines(src_diff)`. Reject if `src_lines < config.min_src_lines` or `src_lines > config.max_src_lines` or `len(src_files) > config.max_src_files`.
12. **`no_test_additions`**: Count added lines (`+`, not `+++`) in `test_code_diff` whose stripped content (after `+`) is non-empty and does not start with `#`, `//`, `/*`, `*`, or `*/`. Reject if `< config.min_test_added_lines`.

- **`_extract_files_from_diff(diff_text: str)` Contract**:
  - Track per-file header state: set `in_header = True` on `diff --git `, and `in_header = False` on the first `@@ ` hunk line (so hunk body lines starting with `+++ ` or `--- ` are never parsed).
  - While `in_header`, parse `--- ` and `+++ ` paths: strip optional surrounding double quotes **before** stripping leading `a/` or `b/` prefix (ignoring `/dev/null`). Prefer the `+++ ` path when non-`/dev/null`, else fall back to the `--- ` path (deleted file). Deduplicate while preserving encounter order.

#### 3.4.3 Prompt Construction & Public Interface Extraction
- Fetch commit body separately via `git log -1 --format=%b <commit_sha>` (never `%B` in prompt assembly).
- Strip trailing Git trailer lines matching case-insensitively `^(?:Signed-off-by|Co-authored-by|Reviewed-by|Acked-by|Tested-by|Change-Id|Reviewed-on|Commit-Queue|Bug|Issue|Fixes|Closes|Feature-map):\s+.*$` (scanning from the bottom of the body across contiguous trailer/blank lines).
- **Prompt sections**:
  - `# Task: {subject}` (always present, single occurrence).
  - If `stripped_body` is non-empty: `## Problem Context\n{stripped_body}`. If `stripped_body` is empty: **omit** `## Problem Context` completely (zero subject duplication), and append `"sparse_commit_message"` to `warnings` when `len(subject) < 80`.
  - **Hint section by `config.prompt_hints`**:
    - `"dir"` (default): `## Affected Scope` listing sorted unique parent directories of `src_files` with trailing `/` (`repository root` for top-level files).
    - `"files"`: `## Affected Modules` listing sorted exact `src_files`.
    - `"none"`: omit the scope/modules section.
  - **`## Expected Interface`** (included only when at least 1 newly added public symbol is found):
    - Extract identifier tokens (`\b[A-Za-z_][A-Za-z0-9_]*\b`) from added lines (`+`, not `+++`) of `test_code_diff`.
    - **Python `src_files`**: parse `git show <commit>:<path>` and `git show <parent>:<path>` (empty if file added at commit) with `ast.parse()`, catching `(subprocess.SubprocessError, SyntaxError, ValueError)` per file. Collect top-level public `FunctionDef`, `AsyncFunctionDef`, `ClassDef`, and public class methods keyed by `(class_name, method_name)` (excluding names starting with `_`). For each newly added symbol whose name is in the test identifier set and absent from `subject + "\n" + stripped_body`, render signature only via `ast.unparse()`:
      - Top-level sync/async function: `def name(args) -> ret` / `async def name(args) -> ret`
      - Top-level class: `class Name(bases)`
      - Newly added public method on an existing class: `class ClassName: def method(args) -> ret` / `class ClassName: async def method(args) -> ret`
    - **Non-Python `src_files`**: scan added lines (`+`, not `+++`) in `src_diff` for:
      - TS/JS: `^export\s+(?:default\s+)?(?:async\s+)?(?:function|class|interface|type|const)\s+(?P<name>[A-Za-z_]\w*)`
      - Go: `^func\s+(?:\([^)]+\)\s*)?(?P<name>[A-Z]\w*)`
      - Rust: `^pub(?:\([^)]+\))?\s+(?:async\s+)?(?:fn|struct|enum|trait)\s+(?P<name>[A-Za-z_]\w*)`
      - Java/C#/Kotlin: `^public\s+(?:static\s+)?(?:(?:final|abstract|readonly|sealed|synchronized|async)\s+)*(?:(?:class|interface|enum|record)\s+(?P<type_name>[A-Za-z_]\w*)|[\w<>\[\], ?]+\s+(?P<method_name>[A-Za-z_]\w*)\s*\()`
      Keep only declarations whose captured symbol name is in the test identifier set and absent from `subject + "\n" + stripped_body`. Truncate each line at the first `{`, `;`, or top-level assignment `=` (paren depth `0`, excluding `=>`, `==`, `!=`, `<=`, `>=`) so arrow functions, constants, and bodies are never leaked.
    - Cap at `15` unique signatures; when non-empty, emit `## Expected Interface` and append `"interface_inferred_from_diff"` to `warnings`.
  - **`## Instructions`**: `"Implement the requested change cleanly, keep edits minimal and focused on production code, and avoid modifying unrelated documentation, lockfiles, or dependency manifests."`

#### 3.4.4 Category, Difficulty, Quality Score & 2-Pass Selection
- **Category (`bugfix` | `feature` | `refactor` | `other`)**:
  1. Conventional prefix on `subject` (case-insensitive): `^(?:fix|bugfix|hotfix|sec|security)(?:\([^)]*\))?!?:` -> `"bugfix"`; `^(?:feat|feature)(?:\([^)]*\))?!?:` -> `"feature"`; `^(?:refactor|perf)(?:\([^)]*\))?!?:` -> `"refactor"`.
  2. Keyword fallback on `subject + " " + stripped_body` (all `re.IGNORECASE` with `\b` word boundaries):
     - Bugfix: `\b(?:fix|fixes|fixed|bug|crash|regression|panic|race|leak|broken|prevent)\b` -> `"bugfix"`
     - Refactor: `\b(?:refactor|simplify|extract|reorganize|clean\s+up|deduplicate|consolidate|optimize)\b` -> `"refactor"`
     - Feature: `\b(?:add|adds|added|implement|introduce|support|enable|create)\b` OR `added_src_files > deleted_src_files` (counted from `--raw` statuses `"A"` vs `"D"` on `src_files`) -> `"feature"`
     - Else -> `"other"`.
- **Difficulty (`Easy` | `Medium` | `Hard`)**:
  - `hunk_count` = number of `@@ ` lines in `src_diff`; `distinct_dirs = len({str(Path(p).parent) for p in src_files})`.
  - `Hard`: `src_lines > 100` or `len(src_files) >= 4` or (`len(src_files) >= 3` and `distinct_dirs >= 2`).
  - `Easy`: `src_lines <= 25` and `len(src_files) == 1` and `hunk_count <= 2`.
  - `Medium`: all remaining cases.
- **Quality Score (integer)**:
  - Base `50`
  - `+15` if `len(stripped_body) >= 40`
  - `+10` if `10 <= src_lines <= 150`
  - `+10` if `test_added_lines >= 5` and `test_code_diff` matches `(?:\bdef\s+test_\w+|\bassert(?:Equal|NotEqual|True|False|Raises|In|NotIn|IsNone|IsNotNone)?\b|\b(?:it|test|expect)\s*\(|\bfunc\s+Test\w+|#\[test\]|@Test\b)`
  - `+10` if `category != "other"`
  - `+5` if `0` `non_code_noise` files were modified in the commit
  - `-15` if `"sparse_commit_message"` in `warnings`
  - `-10` if `"interface_inferred_from_diff"` in `warnings`
- **Ordering & Selection**:
  - Each commit records `commit_ts: int` (from `%ct`) and `scan_order: int`.
  - `strategy == "recent"`: sort by `(-commit_ts, scan_order)`.
  - `strategy == "balanced"`:
    - **Pass 1 (Diverse)**: Round-robin across non-empty category buckets in order `("bugfix", "feature", "refactor", "other")`. Within each bucket, filter to unused candidates whose `set(src_files)` is disjoint from `used_src_files`; pick the candidate maximizing `(int(difficulty not in seen_difficulties), int(bool(candidate_dirs - seen_dirs)), quality_score, commit_ts, -scan_order)` where `candidate_dirs = {str(Path(p).parent) for p in src_files}`. Update `used_src_files`, `seen_difficulties`, and `seen_dirs`. Repeat rounds until no disjoint candidate remains.
    - **Pass 2 (Fill)**: Append remaining unused valid candidates sorted by `(-quality_score, -commit_ts, scan_order)`.

#### 3.4.5 History Modes (`auto` | `commits` | `merges`)
- Format string: `--format=%H|%P|%ct|%s` (parsed with `split("|", 3)`).
- Pass optional `--since=<val>`, `--until=<val>`, and optional `<rev_range>` (followed by `"--"`) safely as list args (`shell=False`).
- `commits`: `git log --no-merges ... -n <max_commits>`.
- `merges`: `git log --first-parent --merges ... -n <max_commits>` using `parent_sha = parents_str.split()[0]` (`merge^1..merge`).
- `auto`: run `commits` scan first; if static valid candidates `< config.max_tasks`, also run `merges` scan (skipping already-seen commit SHAs) before scoring and selection.

#### 3.4.6 Auto `test_cmd.txt`, Optional Worktree Verification & Sandbox/Runner Safety
- **Auto `test_cmd.txt` Inference** (when `config.auto_test_cmd` is True, or `effective_verify` is True with `config.verify_cmd is None`):
  - Select runnable test targets: `test_code_files` whose `--raw` status `!= "D"` (non-deleted at `commit_sha`) and `basename.lower() != "conftest.py"`. If empty (e.g., only `conftest.py` modified), fall back to sorted unique parent directories of non-deleted `test_code_files`.
  - **Python**: locate nearest common ancestor directory `pkg_root` (at `commit_sha` or repo root) containing `pyproject.toml`, `pytest.ini`, or `setup.cfg` (default `"."`). Use `pytest` if `pytest.ini` exists at `pkg_root`, OR `pyproject.toml` contains `"[tool.pytest"`, OR `setup.cfg` contains `"[tool:pytest]"` / `"[pytest]"`, OR none of the runnable target files at `commit_sha` match `\b(?:import\s+unittest|from\s+unittest\b)`.
    - For `pytest`: `["pytest", "-q", *targets]` (adding `"-c", f"{pkg_root}/pyproject.toml", "-o", f"pythonpath={pkg_root}"` when `pkg_root != "."` and `pyproject.toml` exists at `pkg_root`).
    - For `unittest`: `["python3", "-m", "unittest", "-v", *targets]`.
  - **JS/TS**: locate nearest common ancestor `pkg_root` containing `package.json`. Inspect `devDependencies`, `dependencies`, and `scripts.test` for `"vitest"` then `"jest"`:
    - When `pkg_root == "."`: `["npx", "vitest", "run", *rel_targets]` / `["npx", "jest", *rel_targets]` / `["npm", "test"]`.
    - When `pkg_root != "."`: `["npm", "--prefix", pkg_root, "exec", "--", "vitest", "run", *rel_targets]` / `["npm", "--prefix", pkg_root, "exec", "--", "jest", *rel_targets]` / `["npm", "--prefix", pkg_root, "test"]`.
  - **Go**: `pkgs = sorted({"." if str(Path(p).parent) == "." else f"./{Path(p).parent.as_posix()}" for p in targets})` -> `["go", "test", *pkgs]`.
  - **Rust**: `["cargo", "test"]`.
  - **Other stacks**: return `None` (no `test_cmd.txt` written; under `--verify` without `--verify-cmd`, reject candidate cleanly under `"verify_no_test_cmd"` instead of aborting the run).
- **Static Integrity vs. `--verify` Oracle Validation**:
  - In **static mode** (`effective_verify == False`), patch integrity is enforced by `--no-renames`, `-c core.quotepath=false`, and rejecting submodule mode `160000`, binary markers, and diffs lacking `@@ ` hunks (`"binary_or_empty_diff"`), without creating worktrees.
  - In **`--verify` mode** (`effective_verify == True`), walk prioritized candidates until `len(selected) == config.max_tasks`:
    1. Resolve `cmd = list(config.verify_cmd) if config.verify_cmd else infer_test_cmd(...)`. If `cmd is None`, reject `"verify_no_test_cmd"`.
    2. Enter `WorktreeSandbox(self.repo_path, candidate.base_commit)` (guaranteed cleanup on exit).
    3. Write `test_patch.diff` to a temporary file outside the worktree and call `sandbox.apply_patch(tmp_test_patch)`. If `False` -> reject `"patch_check_failed"`.
    4. Call `rc, out, timed_out = sandbox.run_command(cmd, timeout_seconds=config.verify_timeout)`. If `timed_out` -> reject `"verify_timeout"`. If `rc == 0` -> reject `"verify_base_passed"`.
    5. Write `ground_truth.diff` to a temporary file outside the worktree and call `sandbox.apply_patch(tmp_gt_patch)`. If `False` -> reject `"patch_check_failed"`.
    6. Call `rc2, out2, timed_out2 = sandbox.run_command(cmd, timeout_seconds=config.verify_timeout)`. If `timed_out2` -> reject `"verify_timeout"`. If `rc2 != 0` -> reject `"verify_oracle_failed"`.
    7. Mark `verified = True` and attach `test_cmd = cmd` (written to `test_cmd.txt` and populated on `TaskSpec.test_cmd`).
- **Shared `run_command_in_worktree()` & `WorktreeSandbox` / `BenchmarkOrchestrator` Contracts (`sandbox.py`, `runner.py`)**:
  - Module-level function in `src/swe_ai_bench/sandbox.py`:
    `run_command_in_worktree(worktree_path: Path, cmd: list[str], timeout_seconds: int = 300) -> tuple[int, str, bool]`
    - Starts from `_clean_git_env()`.
    - Prepends `str(worktree_path / "src")` **only** `if (worktree_path / "src").is_dir()`, followed by `str(worktree_path)` to `PYTHONPATH`.
    - If `(worktree_path / ".venv" / "bin").is_dir()`, sets `VIRTUAL_ENV = str(worktree_path / ".venv")` and prepends `.venv/bin` to `PATH`.
    - Runs `subprocess.run(cmd, cwd=worktree_path, env=env, capture_output=True, text=True, timeout=timeout_seconds)` (`shell=False`).
    - On `subprocess.TimeoutExpired` returns `(124, combined_partial_output, True)`; on `OSError` / `Exception` returns `(1, str(exc), False)`; otherwise `(proc.returncode, f"{proc.stdout}\n{proc.stderr}", False)`.
  - `WorktreeSandbox.run_command(self, cmd: list[str], timeout_seconds: int = 300)` delegates to `run_command_in_worktree(self.worktree_path, cmd, timeout_seconds=timeout_seconds)`.
  - `BenchmarkOrchestrator._run_command_in_worktree(self, worktree_path: Path, cmd: list[str]) -> tuple[int, str]` delegates to `run_command_in_worktree(worktree_path, cmd, timeout_seconds=self.timeout_seconds)` and returns `(rc, output)` (preserving compatibility with callers passing plain `Path` fixtures).
  - `WorktreeSandbox.apply_patch(self, patch_path: Path | None) -> bool`:
    - Parse header-only `+++ b/<path>` and `--- a/<path>` paths (between `diff --git ` and first `@@ `, unquoting if quoted, ignoring `/dev/null`).
    - For every target path, reject immediately (`return False`, zero filesystem mutations) if path is absolute, contains `"\x00"` or `".."` segments, or `(worktree_root / rel_target).resolve()` is not contained within `worktree_root.resolve()`.
    - Reset every validated target via `git checkout HEAD -- <rel_target>` (unlinking newly created untracked target file inside worktree if checkout exits non-zero), then run `git apply --whitespace=nowarn <patch_path>`.
  - `BenchmarkOrchestrator.evaluate_single_run()`: capture `patch_ok = sandbox.apply_patch(task.test_patch_path)`. When `not patch_ok`, skip `_run_command_in_worktree()` and set `v_code = 1`, `tests_passed = 0`, `tests_failed = 1`, `pass_at_1 = False`.
- **Report CSS Fallback (`src/swe_ai_bench/report.py`)**:
  - Add `.diff-standard { background: rgba(148, 163, 184, 0.2); color: #cbd5e1; }` alongside `.diff-easy`, `.diff-medium`, and `.diff-hard`.

#### 3.4.7 Idempotent Re-Mining, Task Indexing & `--overwrite`
- When `output_dir.exists()` and `output_dir.is_dir()`, scan immediate child directories:
  - **Existing mined SHAs**: collect `sha[:7].lower()` from both `(child / "meta.json")` (`commit_sha` string if valid JSON dict) AND directory names matching `^TASK-(\d+)-([0-9a-fA-F]{7,40})$` (supports v1.1 mined folders lacking `commit_sha`). Record mapping `existing_sha_dirs[sha7] -> list[Path]` strictly for directories matching `^TASK-\d+-[0-9a-fA-F]{7,40}$` (never manual non-SHA folders like `TASK-001-fix-discount-rounding`).
  - **Index counter**: parse `int(m.group(1))` from every child directory matching `^TASK-(\d+)-` (including manual folders) into `max_existing_idx` (default `0`).
- **When `not config.overwrite`**:
  - Commits whose `commit_sha[:7].lower()` is in `existing_shas` are rejected under `"already_mined"`.
  - Newly selected tasks are numbered starting at `next_idx = max_existing_idx + 1`.
- **When `config.overwrite`**:
  - Existing SHAs are NOT rejected under `"already_mined"`.
  - Selected tasks are numbered starting at `next_idx = 1`.
  - **Only when `not config.dry_run`**: for each selected commit, remove any pre-existing mined SHA directories in `existing_sha_dirs[sha7]` (preventing duplicate `TASK-004-<sha7>` + `TASK-001-<sha7>`) before writing `TASK-NNN-<sha7>`; manually curated non-SHA folders are never deleted.
- **When `config.dry_run`**: create zero directories, delete zero directories, write zero files, and construct returned `TaskSpec` objects with `test_patch_path = None` and `ground_truth_patch_path = None`.

#### 3.4.8 Python & CLI Signatures (`miner.py`, `cli.py`)
- `GitTaskMiner.mine_tasks(self, output_dir: Path, max_tasks: int = 10, *, config: MineConfig | None = None) -> list[TaskSpec]`:
  - When `config is None`, constructs `MineConfig(max_tasks=max_tasks)`. When `config is not None`, `config` takes precedence. Delegates to `mine_tasks_with_summary()`.
- `GitTaskMiner.mine_tasks_with_summary(self, output_dir: Path, config: MineConfig | None = None) -> MiningSummary`: runs `validate_mine_config()` then executes the full pipeline.
- CLI `swe-ai-bench mine-tasks` adds optional flags:
  `--max-commits` (`500`), `--rev-range`, `--since`, `--until`, `--history-mode` (`auto|commits|merges`), `--strategy` (`balanced|recent`), `--min-lines` (`1`), `--max-lines` (`400`), `--max-files` (`10`), `--min-test-lines` (`1`), `--prompt-hints` (`dir|none|files`), `--include-path` (repeatable), `--exclude-path` (repeatable), `--lang` (repeatable), `--allow-mixed-stacks`, `--allow-manifest-changes`, `--include-noise`, `--auto-test-cmd`, `--verify`, `--verify-cmd`, `--verify-timeout` (`120`), `--dry-run`, `--overwrite`.
- `swe-ai-bench run` auto-mining fallback keeps `GitTaskMiner(args.repo).mine_tasks(output_dir=args.tasks_dir, max_tasks=5)` using the default static quality filters.
- **Packaging & Runtime Floor (`pyproject.toml`, `README.md`)**:
  - `pyproject.toml`: set `requires-python = ">=3.14"`, `[tool.ruff] target-version = "py314"`, and `[tool.mypy] python_version = "3.14"` (preserving `dependencies = []`).
  - `README.md`: update the Python version badge (`Python 3.14+`, `Python-3.14%2B`) and Requirements bullet (`Python 3.14+`) in lockstep with `pyproject.toml` so `check_agents_md.py` verifies `Python 3.14 consistent`.

---

## 4. Alternatives Considered & Trade-Offs

1. **LLM-Powered Prompt Rewriting Inside `mine-tasks`**:
   - *Rejected by author & intent boundary*: Invoking an external LLM to synthesize problem statements breaks `swe-ai-bench`'s zero-dependency, offline, deterministic design, adds uncontrolled cost during mining, and risks hallucinating requirements inconsistent with `test_patch.diff`. Deterministic body/trailer cleanup + configurable directory hints + AST/regex public-interface signature extraction resolves naming ambiguity offline with zero test-assertion leakage.
2. **Always-On Worktree Oracle Verification by Default**:
   - *Rejected by author & human decision*: Running test suites inside detached worktrees for every candidate commit by default slows Quickstart from ~2 seconds to several minutes and fails when mining on a workstation lacking the target repository's test dependencies. Keeping static mining with strict structural/diff gates as the fast default and exposing opt-in `--verify` / `--verify-cmd` gives operators speed by default and full `FAIL_TO_PASS` + oracle guarantees on demand.
3. **Strict Hard-Drop File Deduplication vs. Two-Pass Soft Diversity Selection**:
   - *Rejected by author*: Permanently dropping any candidate whose files overlap an already-selected task starves small or young repositories (yielding fewer tasks than `--max-tasks` even when valid commits exist). Two-pass selection (disjoint-file balanced bucket pass first, quality-ranked fill pass second) maximizes diversity across active repositories while preserving yield on small repositories.

---

## 5. Risks, Failure Modes & Mitigations

| Risk / Failure Mode | Impact | Mitigation |
| :--- | :--- | :--- |
| Option injection via untrusted `--rev-range` or `--since` strings starting with `-` | Arbitrary `git log` flag injection | Reject `rev_range` starting with `-` or containing whitespace/NUL; pass dates as single `--since=<val>` / `--until=<val>` args; pass `"--"` terminator; always use `shell=False` |
| Crafted `test_patch.diff` containing `../../` paths during `apply_patch()` reset | Arbitrary file deletion outside worktree | Enforce resolved worktree-root containment (`relative_to(worktree_root)`) before any `git checkout` or `unlink` in `WorktreeSandbox.apply_patch()` |
| Untrusted target repo tests hanging or mutating environment during `--verify` | Hung CLI or polluted main working tree | Opt-in only (`--verify` / `--verify-cmd`), isolated in detached `WorktreeSandbox`, bounded by `--verify-timeout` with guaranteed `__exit__()` cleanup |
| Python `ast.parse()` failing on historical commit syntax errors or Python 2 files | Unhandled crash during interface extraction | Catch `(subprocess.SubprocessError, SyntaxError, ValueError)` per file and skip interface extraction for that file without aborting mining |
| Auto-detected `test_cmd` fails on custom monorepo layouts or unsupported languages during `--verify` | False oracle rejection or run crash | Reject unsupported stacks cleanly as `verify_no_test_cmd`, support explicit `--verify-cmd` override, and report exact rejection counts in CLI output |
| New `meta.json` fields, `Easy`/`Medium`/`Hard` difficulty, and default `balanced` strategy impact existing miner tests | Regression in `tests/test_sandbox_and_miner.py` (`test_git_task_miner_writes_meta_json_with_truncation_and_first_paragraph`, `_build_mined_meta`) | Update affected miner unit tests in Stage 3 to assert the new v1.2 contract and `--strategy recent` / `balanced` behavior while keeping `report.py` backward-compatible with legacy 6-key `meta.json` files and adding `.diff-standard` CSS |
| Legacy `mine_tasks(output_dir, max_tasks)` Python callers break if signature changes | Downstream API breakage | Keep `mine_tasks(output_dir: Path, max_tasks: int = 10, *, config: MineConfig | None = None)` backward-compatible and expose `mine_tasks_with_summary()` additively |

---

## 6. Policy, Security & Quality Constraints

- [x] **Subprocess Safety (`shell=False`)**: All `git` commands and optional `--verify-cmd` invocations execute as argument lists with `shell=False`; `--rev-range` rejects option flags and whitespace; `run_command_in_worktree()` strips inherited `GIT_*` hook env vars.
- [x] **Input Validation & Path Containment**: `validate_mine_config()` validates numeric bounds, enums, language names, repo Git validity, `--verify-cmd` quoting/non-emptiness, and ref safety fail-fast (exit code `2`) before creating directories or worktrees; `WorktreeSandbox.apply_patch()` enforces worktree-root containment before any file reset/unlink.
- [x] **Anti-Gaming & Zero-Leakage**: Hidden test assertions and implementation bodies/expressions are never written to `prompt.md`; default `--prompt-hints dir` protects Layer 2 `file_relevance_precision`; `runner.py` fails closed when `apply_patch()` returns `False`.
- [x] **Zero External Dependencies & Privacy**: Pure Python 3.14+ stdlib (`ast`, `fnmatch`, `pathlib`, `re`, `shlex`, `subprocess`, `dataclasses`, `json`); zero hardcoded workstation paths, private repo names, or credentials; `make verify` runs offline under 10s.

---

## 7. Adversarial Review & Sign-Off

- **Spec Gate Verdict**: [x] PASSED by `adversarial-review` (stateless Goldfish review; Pass 2 `pass` — 0 Blockers, 0 Important, 0 Nits)
- **Sign-off**: [x] Approved by @cc4i on 2026-12-10 (mirrors front matter)
- **Ready for Stage 2b (Plan)**: `docs/plans/2026-12-10-representative-task-mining-plan.md`
