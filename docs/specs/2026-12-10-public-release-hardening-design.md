---
slug: public-release-hardening
kind: spec
status: approved
approved_by: "@cc4i"
approved_on: 2026-12-10
---

# Spec: Public Release Hardening & Table-Driven Documentation

**Linked Intent**: [`2026-12-10-public-release-hardening-intent.md`](../intent/2026-12-10-public-release-hardening-intent.md)  
**Author**: @cc4i (with Spec Architect)  
**Date**: 2026-12-10  

---

## 1. Overview & Scope

- **Summary**: Harden `swe-ai-bench` for open-source public release by removing all non-public adapters, model identifiers, project-specific catalog entries, and private evaluation artifacts; excluding `.eval/` and `.evals/` via `.gitignore` without deleting local files; fixing multi-repo correctness bugs; adding MIT licensing and zero-dependency `pyproject.toml` packaging; shipping sanitized synthetic `examples/`; rewriting `README.md` with clear reference tables and multi-repository instructions; and preparing a clean 2-commit orphan `main` baseline authored with the GitHub noreply identity.
- **Target Users**: Open-source software engineers, AI platform teams, and benchmark authors evaluating coding agents against arbitrary Git repositories.
- **In Scope**:
  1. **Sanitization & Exclusion**: Remove the non-public CLI adapter, project-specific task catalog, and non-public model identifiers across `src/`, `tests/`, and `docs/`. Add `.eval/` and `.evals/` to `.gitignore`, untrack `.evals/` via `git rm -r --cached .evals/` (preserving local files on disk), and sanitize `docs/` (`@cc4i`, relative links, removal of personal share URLs).
  2. **Code Hardening & Bug Fixes**: Fix the `miner.py` `" log"` argument bug, replace the hardcoded CPRT/Pass ROI badge in `report.py` with dynamic lowest-CPRT computation and `(tool, model)` keying, remove project-specific `PYTHONPATH` and lockfile assumptions in `runner.py` and `sandbox.py`, and support environment-configurable brain directory lookup (`ANTIGRAVITY_BRAIN_DIR`) plus optional per-task `meta.json` metadata.
  3. **Packaging & License**: Add MIT `LICENSE` and zero-dependency `pyproject.toml` (`requires-python = ">=3.10"`, `swe-ai-bench` console script).
  4. **Sanitized Examples**: Add `examples/matrix.example.json` and a self-contained 6-file synthetic task under `examples/tasks/TASK-001-fix-discount-rounding/`.
  5. **Table-Driven `README.md`**: Rewrite `README.md` with structured tables for 4-layer metrics, Dual-Angle scoring weights and normalization, `diff_churn_score`, task folder file contracts, `matrix.json` schemas, and multi-repository/multi-stack `--test-cmd` guides.
  6. **Clean 2-Commit Public Git Baseline**: Create a clean 2-commit orphan `main` (`C1` release commit + `C2` SDLC SHA stamp commit) authored by `CC <46365490+cc4i@users.noreply.github.com>`.
- **Out of Scope**:
  - Force-pushing rewritten history or deleting remote branches without explicit human confirmation.
  - Modifying managed `.sdlc/` starter scripts except where existing local allowlist patches reference removed paths.
  - Adding third-party runtime dependencies (package remains pure Python 3.10+ stdlib).

---

## 2. User Stories & Acceptance Criteria (Gherkin Scenarios)

### Story 1: Sanitized Public Repository, `.eval/`+`.evals/` Gitignore & Adapter Surface
**As an** open-source maintainer  
**I want** all non-public adapters, model identifiers, project-specific catalogs, and private evaluation artifacts removed or gitignored  
**So that** switching the repository to public exposes zero confidential data while preserving local evaluation files on disk.

#### Scenario 1.1: Public adapters, pricing table, default matrix, and configurable brain directory
```gherkin
Given the public source package under src/swe_ai_bench/
When a caller inspects adapters.py, cli.py, telemetry.py, and report.py
Then only AntigravityAdapter ("antigravity"/"agy"), ClaudeCodeAdapter ("claude-code"/"claude"), and CommandTemplateAdapter are registered
And DEFAULT_MATRIX in cli.py uses ("antigravity", "claude-opus-5-5"), ("antigravity", "gemini-4-neon"), and ("claude-code", "claude-opus-5-5")
And MODEL_PRICING_PER_1M defines the exact public model rates specified in Section 3.3
And DEFAULT_TASK_CATALOG is empty ({}), with load_task_catalog(tasks_dir) merging optional per-task meta.json over task_id defaults
And resolve_brain_dir(brain_dir) returns brain_dir if provided, else $ANTIGRAVITY_BRAIN_DIR if non-empty, else Path.home().joinpath(*DEFAULT_BRAIN_PARTS)
And adapters.py uses BENCHMARK_FULL_TRANSCRIPT instead of any non-public transcript environment variable
```

#### Scenario 1.2: Unsupported tool or missing brain directory
```gherkin
Given a MatrixEntry specifying an unknown tool name without a command_template
When create_adapter(entry) is called
Then it raises ValueError listing only "antigravity", "claude-code", or command_template
And when monitor runs with a non-existent brain directory, it prints a clean status message and exits 0
```

#### Scenario 1.3: Private `.eval/` and `.evals/` exclusion without deleting local files
```gherkin
Given local private benchmark artifacts exist under .evals/ on disk
When .gitignore is updated with ".eval/" and ".evals/" and "git rm -r --cached .evals/" is executed
Then git ls-files reports 0 tracked files under .eval/ or .evals/
And git status reports 0 untracked files under .eval/ or .evals/
And existing local files under .evals/ remain intact on the maintainer's disk
```

---

### Story 2: Multi-Repo Correctness Bug Fixes & Packaging
**As an** engineer benchmarking an arbitrary external Git repository  
**I want** `swe-ai-bench` to install cleanly via `pyproject.toml`, mine full commit messages, compute dynamic ROI badges, and avoid project-specific path assumptions  
**So that** benchmarks work reliably across any Python, TypeScript, Go, or Rust repository.

#### Scenario 2.1: Full commit message mining in `GitTaskMiner`
```gherkin
Given a target Git repository with a commit having a multi-line body that modifies both source and test files
When GitTaskMiner.mine_tasks() extracts tasks from that commit
Then it invokes ["git", "log", "-1", "--format=%B", commit_sha] without leading whitespace in "log"
And the generated prompt.md contains the full commit body rather than falling back to the single-line subject
```

#### Scenario 2.2: Dynamic lowest-CPRT badge, cross-tool keying, and zero-resolved edge case in `report.py`
```gherkin
Given benchmark summaries across multiple (tool, model) configurations
When _build_html_report() renders model scorecards and per-task rows
Then Angle 1 and Angle 2 winner badges and per-task lookups are keyed by (tool, model) rather than model alone
And min_cprt is computed across all configurations with non-None cprt_usd
And every configuration matching min_cprt receives "Lowest CPRT ($X.XXXX/Pass)" computed from its actual cprt_usd
And non-winner cards that do not match min_cprt receive the neutral "Contender" pill
And when all configurations have cprt_usd = None (0 resolved tasks), no hardcoded dollar figure is rendered
And configuration colors are assigned deterministically by index from fallback_palette without a hardcoded model_colors map
```

#### Scenario 2.3: Generic `runner.py` PYTHONPATH, tracked-only lockfiles, and zero-dep `pyproject.toml`
```gherkin
Given a target repository with its own directory layout and optional uv.lock
When BenchmarkOrchestrator executes a run inside WorktreeSandbox
Then PYTHONPATH includes only "<worktree>/src" (when that directory exists) and "<worktree>" (never project-specific paths)
And WorktreeSandbox only resets "uv.lock" when tracked at HEAD (no hardcoded sub-project lockfile paths)
And pyproject.toml defines requires-python = ">=3.10", dependencies = [], and console script swe-ai-bench = "swe_ai_bench.cli:main"
```

---

### Story 3: Table-Driven `README.md` & Synthetic `examples/`
**As a** first-time open-source user  
**I want** a clear `README.md` with structured comparison tables and runnable synthetic examples  
**So that** I can understand every metric, define custom tasks, and test any repository within minutes.

#### Scenario 3.1: Clear metric tables and multi-repo guides in `README.md`
```gherkin
Given a user reading README.md
When they inspect the Metrics, Scoring, Task Definition, and Multi-Repo sections
Then README.md presents structured Markdown tables for all 4 telemetry layers (metric, formula/source, unit, direction)
And presents a Dual-Angle scoring table (Angle 1 vs. Angle 2 weights and cohort normalization) plus a diff_churn_score interpretation table
And documents task folder anatomy, matrix.json schema, command_template adapters, and multi-language --test-cmd / test_cmd.txt examples
And python3 .sdlc/scripts/check_agents_md.py verifies every repo-rooted backtick path and Python version claim exits 0
```

#### Scenario 3.2: Synthetic example matrix and task pass end-to-end validation
```gherkin
Given examples/matrix.example.json and examples/tasks/TASK-001-fix-discount-rounding/
When a user inspects or executes swe-ai-bench against a matching synthetic repository
Then examples/tasks/TASK-001-fix-discount-rounding/ contains base_commit.txt, prompt.md, test_patch.diff, ground_truth.diff, test_cmd.txt, and meta.json
And examples/ contains valid JSON and non-empty task artifacts with zero non-public identifiers
```

---

### Story 4: Clean Public Git Baseline Compatible with SDLC SHA Gates
**As a** repository owner toggling GitHub visibility from private to public  
**I want** a clean 2-commit orphan `main` history with zero leaked blobs or corporate email metadata that still passes every SDLC verification check  
**So that** `make verify`, `make eval`, and GitHub Actions CI pass on the public repository with zero leaked history.

#### Scenario 4.1: 2-commit orphan baseline passes all SDLC SHA reachability gates via native pre-commit
```gherkin
Given all sanitized changes are staged on a non-main orphan branch (release/v1.0.0-clean) with author and committer set to "CC <46365490+cc4i@users.noreply.github.com>"
When Commit 1 (C1) is created with all YAML plans at status: approved, all build steps [x], Ship box unticked, no shipped SHA, and regenerated docs/INDEX.md
And Commit 2 (C2) stamps C1's short SHA into docs/FEATURE-MAP.md, sets status: shipped, shipped: <C1>, and [x] Ship on both plans, updates the 2026-12-09 review SHA note, and regenerates docs/INDEX.md
Then both C1 and C2 pass .githooks/pre-commit natively without --no-verify
And after renaming release/v1.0.0-clean to main and pruning reflog/unreachable objects, git rev-list --all --count equals 2
And every commit author/committer email is "46365490+cc4i@users.noreply.github.com"
And zero git blobs or commit messages across all refs match corporate emails, local workstation paths, or private benchmark strings
And make verify and make eval both exit 0
```

#### Scenario 4.2: Remote force-push and branch deletion gated on human approval
```gherkin
Given the local clean 2-commit main branch is verified
When preparing to update the remote origin
Then no git push --force or remote branch deletion runs without explicit human confirmation
```

---

## 3. Architecture & Interface Contracts

### 3.1 System Architecture Diagram (Mermaid)

```mermaid
flowchart LR
    CLI["swe-ai-bench CLI<br/>(cli.py)"] --> Loader["TaskLoader / GitTaskMiner<br/>(miner.py)"]
    CLI --> Runner["BenchmarkOrchestrator<br/>(runner.py)"]
    Loader -->|"TaskSpec + load_task_catalog(tasks_dir)"| Runner
    Runner -->|"Create & Cleanup"| Sandbox["WorktreeSandbox<br/>(sandbox.py)"]
    Runner -->|"Dispatch headless CLI"| Adapters["Tool Adapters<br/>(Antigravity / Claude / CommandTemplate)"]
    Adapters -->|"Execute in isolated worktree"| Sandbox
    Adapters -->|"stdout / stderr / transcript"| Telemetry["TelemetryParser<br/>(telemetry.py)"]
    Sandbox -->|"git diff --numstat (pre-test)"| Telemetry
    Runner -->|"Apply test_patch.diff & run test_cmd"| Sandbox
    Telemetry -->|"4-Layer BenchmarkRunRecord"| Reports["ReportGenerator<br/>(report.py)"]
    Reports -->|"results.jsonl + report.md + report.html"| Out[("Output Directory")]
```

### 3.2 Sequence Diagram for Complex Flows (Mermaid)

```mermaid
sequenceDiagram
    autonumber
    actor User as "Benchmark Engineer"
    participant CLI as "swe-ai-bench CLI"
    participant Runner as "BenchmarkOrchestrator"
    participant Sandbox as "WorktreeSandbox"
    participant Adapter as "Tool Adapter (agy / claude / template)"
    participant Report as "ReportGenerator"

    User->>CLI: swe-ai-bench run --repo <REPO> --tasks-dir <TASKS> --matrix <MATRIX>
    CLI->>Runner: Load TaskSpec list, tasks_dir, and MatrixEntry list
    loop For each (TaskSpec, MatrixEntry)
        Runner->>Sandbox: git worktree add --detach <TMP_WT> <base_commit>
        Runner->>Adapter: execute(worktree_path, prompt, model, timeout)
        alt Agent completes within timeout
            Adapter-->>Runner: stdout, stderr, wall_clock_seconds, timed_out=false
        else Agent exceeds timeout
            Adapter->>Adapter: Terminate subprocess
            Adapter-->>Runner: partial logs, timed_out=true
        end
        Runner->>Sandbox: capture_diff_stats() BEFORE applying test_patch.diff
        Sandbox-->>Runner: lines_added, lines_deleted, edited_files, raw_diff
        Runner->>Sandbox: apply_patch(test_patch.diff) & run test_cmd
        Sandbox-->>Runner: verification_exit_code, test runner output
        Runner->>Runner: Compute 4-layer metrics & BenchmarkRunRecord
        Runner->>Sandbox: git worktree remove --force <TMP_WT> (finally)
        Runner->>Report: generate_reports(records, output_dir, task_catalog)
    end
    Report-->>User: results.jsonl, report.md, report.html, LIVE_STATUS.md
```

### 3.3 Data Models & Schemas

#### Matrix Configuration Schema (`matrix.json`)
```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "title": "BenchmarkMatrix",
  "type": "array",
  "minItems": 1,
  "items": {
    "type": "object",
    "properties": {
      "tool": { "type": "string", "minLength": 1 },
      "model": { "type": "string", "minLength": 1 },
      "command_template": { "type": ["string", "null"] },
      "env": {
        "type": "object",
        "additionalProperties": { "type": "string" }
      }
    },
    "required": ["tool", "model"],
    "additionalProperties": false
  }
}
```

#### Task Directory Contract (`<tasks_dir>/<TASK-ID>/`)

| File | Required | Purpose |
| :--- | :--- | :--- |
| `base_commit.txt` (or `base_sha.txt`) | Yes | Git commit SHA checked out into the ephemeral worktree |
| `prompt.md` (or `prompt.txt`) | Yes | Task instructions passed to the coding agent |
| `test_patch.diff` (or `eval_patch.diff`) | Recommended | Hidden verification tests applied *after* agent exit and diff capture |
| `ground_truth.diff` | Optional | Reference source patch used as denominator for `diff_churn_score` and `relevant_files` |
| `test_cmd.txt` | Optional | Per-task verification command overriding `--test-cmd` |
| `meta.json` | Optional | Display metadata (`short_id`, `title`, `difficulty`, `summary`, `criteria`, `files`) |

#### Per-Task `meta.json` Data Flow (`report.py` / `runner.py` / `cli.py`)
- `BenchmarkRunRecord` and `RunMeta` (`results.jsonl` schema) remain unchanged for backward compatibility.
- `report.py` defines `DEFAULT_TASK_CATALOG: dict[str, dict[str, str]] = {}` and `load_task_catalog(tasks_dir: Path | None) -> dict[str, dict[str, str]]`, which reads `<tasks_dir>/<task_id>/meta.json` (if `tasks_dir` is provided and exists), merges any string values for keys `{"short_id", "title", "difficulty", "summary", "criteria", "files"}` over the generic `task_id` defaults, and skips unreadable or invalid JSON files cleanly.
- `_get_task_meta(task_id: str, task_catalog: dict[str, dict[str, str]] | None = None)`, `_build_markdown_report(..., task_catalog=None)`, `_build_html_report(..., task_catalog=None)`, and `generate_reports(records, output_dir, task_catalog=None)` accept the optional `task_catalog` mapping.
- `BenchmarkOrchestrator.__init__()` accepts optional `tasks_dir: Path | None = None` (passed by `cli.py` `run`), loading `task_catalog = load_task_catalog(self.tasks_dir)` for `generate_reports()`.
- `swe-ai-bench report` adds optional `--tasks-dir` (default `None`) and passes `task_catalog = load_task_catalog(args.tasks_dir)` to `generate_reports()`.

#### Pricing Table (`MODEL_PRICING_PER_1M` in `telemetry.py`)
Substrings are matched in order (most-specific keys before family prefixes); values are `(input_usd_per_1m, output_usd_per_1m)`:

| Model Key | Input ($/1M) | Output ($/1M) |
| :--- | :---: | :---: |
| `claude-opus-5-5` | `4.00` | `20.00` |
| `claude-opus-5.5` | `4.00` | `20.00` |
| `claude-sonnet-5-5` | `2.00` | `10.00` |
| `claude-sonnet-5.5` | `2.00` | `10.00` |
| `claude-haiku-5-5` | `0.10` | `0.50` |
| `claude-haiku-5.5` | `0.10` | `0.50` |
| `claude-opus-4-6` | `5.00` | `25.00` |
| `claude-sonnet-4-6` | `3.00` | `15.00` |
| `claude-opus` | `4.00` | `20.00` |
| `claude-sonnet` | `2.00` | `10.00` |
| `claude-haiku` | `0.10` | `0.50` |
| `gemini-4-carbon` | `4.00` | `20.00` |
| `gemini-4-neon` | `3.00` | `15.00` |
| `gemini-4-hydrogen` | `1.50` | `7.50` |
| `gemini-3.8-flash` | `0.75` | `3.75` |
| `gemini-3.5-flash-lite` | `0.30` | `2.50` |
| `gemini-3.1-pro` | `2.00` | `12.00` |
| `gemini-pro` | `2.00` | `12.00` |
| `gemini-flash` | `0.75` | `3.75` |
| `gpt-5.4` | `2.50` | `15.00` |
| `gpt-5.2-pro` | `21.00` | `168.00` |
| `gpt-5.2` | `1.75` | `14.00` |
| `gpt-5` | `1.25` | `10.00` |
| `gpt-4.1` | `2.00` | `8.00` |
| `default` | `2.50` | `10.00` |

#### `pyproject.toml` Contract Pins
- `requires-python = ">=3.10"`
- `dependencies = []` (zero third-party runtime dependencies)
- `[project.scripts]` exposes `swe-ai-bench = "swe_ai_bench.cli:main"`
- `[tool.ruff] target-version = "py310"` and `[tool.mypy] python_version = "3.10"` (aligned with `check_agents_md.py`)

### 3.4 API, CLI, Adapter & Release Workflow Contracts

- **Built-in Adapters (`create_adapter`)**:
  - `antigravity` / `agy` -> `["agy", "-p", prompt, "--model", model, "--dangerously-skip-permissions"]`
  - `claude-code` / `claude` -> `["claude", "-p", prompt, "--dangerously-skip-permissions"]` with `ANTHROPIC_MODEL=model` and `CLAUDE_MODEL=model`
  - Custom `command_template` -> `CommandTemplateAdapter` substituting `{model}` and `{prompt}` with `BENCHMARK_MODEL` and `BENCHMARK_PROMPT` env vars (`shell=False` via `shlex.split`)
- **Brain Directory & Transcript Resolution (`adapters.py`, `telemetry.py`, `cli.py`)**:
  - `resolve_brain_dir(brain_dir: Path | None = None) -> Path` returns `brain_dir` when given, else `Path(os.environ["ANTIGRAVITY_BRAIN_DIR"]).expanduser()` when non-empty, else `Path.home().joinpath(*DEFAULT_BRAIN_PARTS)` built from path segments (never emitting literal legacy dot-directory strings in tracked files).
  - `parse_agent_telemetry()` in `telemetry.py`, `summarize_brain_conversations()` and `BaseToolAdapter.execute()` in `adapters.py`, and `_run_monitor()` in `cli.py` all use `resolve_brain_dir(...)`.
  - Full-transcript output mode reads `BENCHMARK_FULL_TRANSCRIPT` (`in ("1", "true", "TRUE")`).
  - `cli.py` `--brain-dir` help text reads: `"Path to Antigravity brain directory (defaults to $ANTIGRAVITY_BRAIN_DIR or standard Antigravity brain directory)"`.
- **`DEFAULT_MATRIX` (`cli.py`)**:
  - `[MatrixEntry(tool="antigravity", model="claude-opus-5-5"), MatrixEntry(tool="antigravity", model="gemini-4-neon"), MatrixEntry(tool="claude-code", model="claude-opus-5-5")]`
- **HTML Scorecard Badges & Colors (`report.py`)**:
  - Winner flags `is_a1_win` and `is_a2_win` compare `(s["tool"], s["model"])`, and per-task lookup uses `(r.meta.task, r.meta.tool, r.meta.model)`.
  - `min_cprt = min((s["cprt_usd"] for s in summaries if s["cprt_usd"] is not None), default=None)`.
  - Each card appends `'🏆 #1 Speed &amp; Eng'` (Angle 1 winner), `'💎 #1 Pure Accuracy &amp; Quality'` (Angle 2 winner), `f'💰 Lowest CPRT (${s["cprt_usd"]:.4f}/Pass)'` (when `min_cprt` matches within `1e-9`), or `'⚖️ Contender'` if none apply.
  - Card colors cycle deterministically over `fallback_palette = ["#38bdf8", "#a855f7", "#22c55e", "#f59e0b", "#ec4899", "#14b8a6"]`.
- **CLI Subcommands (`swe-ai-bench` / `python3 -m swe_ai_bench`)**:
  - `init-task --tasks-dir <DIR> --id <TASK_ID> [--base-commit <SHA>]`
  - `mine-tasks --repo <REPO_PATH> --output <TASKS_DIR> [--max-tasks <N>]`
  - `run --repo <REPO_PATH> --tasks-dir <TASKS_DIR> --output-dir <OUT_DIR> [--matrix <MATRIX.json>] [--test-cmd <CMD>] [--lint-cmd <CMD>] [--timeout <SEC>]`
  - `report --input <RESULTS.jsonl> --output-dir <OUT_DIR> [--tasks-dir <TASKS_DIR>]`
  - `monitor [--brain-dir <DIR>] [--limit <N>] [--follow | --no-follow] [--full]`
- **Synthetic `examples/` Inventory**:
  - `examples/matrix.example.json`: 4 entries (`antigravity` + `claude-opus-5-5`, `antigravity` + `gemini-4-neon`, `claude-code` + `claude-opus-5-5`, and `codex` + `gpt-5.2` via `command_template`)
  - `examples/tasks/TASK-001-fix-discount-rounding/`: `base_commit.txt` (`<REPLACE_WITH_TARGET_REPO_BASE_COMMIT_SHA>`), `prompt.md`, `test_patch.diff`, `ground_truth.diff`, `test_cmd.txt` (`python3 -m unittest discover -s tests -v`), and `meta.json`.
- **2-Commit Clean Public Baseline Sequence (`C1` -> `C2`)**:
  - Run on `git checkout --orphan release/v1.0.0-clean` with `GIT_AUTHOR_NAME=CC`, `GIT_AUTHOR_EMAIL=46365490+cc4i@users.noreply.github.com`, `GIT_COMMITTER_NAME=CC`, `GIT_COMMITTER_EMAIL=46365490+cc4i@users.noreply.github.com`.
  - **Commit `C1`**: Stage all sanitized files with `2026-12-09-adopt-sdlc-v1-1-plan.md` and the hardening plan at `status: approved` (`- [x]` on build steps, `- [ ] **Ship**` unticked, no `shipped:` field) and regenerated `docs/INDEX.md`; commit cleanly via `.githooks/pre-commit`.
  - **Commit `C2`**: Stamp `C1` short SHA into `docs/FEATURE-MAP.md` (`Verified against \`<C1>\` (2026-12-10)`), set `status: shipped`, `shipped: <C1>`, and `- [x] **Ship**` on both plans, update the `2026-12-09` review doc SHA note, regenerate `docs/INDEX.md`, and commit cleanly via `.githooks/pre-commit`.
  - Rename `release/v1.0.0-clean` to `main` (`git branch -M release/v1.0.0-clean main`), expire reflogs and run `git gc --prune=now`, then run `make verify`, `make eval`, and a zero-leak scan across all git objects before requesting human approval to push to `origin`.

### 3.5 Historical Documentation Sanitization Inventory

| File | Sanitization Action |
| :--- | :--- |
| `docs/FEATURE-MAP.md` | Replace non-public brain directory wording in `monitor` entry with Antigravity brain directory; stamp `C1` SHA in `C2` |
| `docs/intent/000-gemini-pre-research-notes.md` | Redact personal share URLs and replace non-public model/tool names with public equivalents |
| `docs/intent/001-swe-ai-benchmark-harness.md` | Replace previous author handle with `@cc4i`, remove personal share link, replace non-public model names |
| `docs/intent/002-live-progress-streaming.md` | Replace non-public brain path wording with `$ANTIGRAVITY_BRAIN_DIR` / Antigravity brain directory |
| `docs/intent/2026-12-09-adopt-sdlc-v1-1-intent.md` | Replace previous author handle with `@cc4i` and non-public tool/fixture notes with generic descriptions |
| `docs/specs/001-initial-mvp.md` | Replace previous sign-off handle with `@cc4i`, convert workstation `file://` link to relative link, replace non-public model names |
| `docs/specs/002-live-progress-streaming.md` | Replace non-public brain path wording with `$ANTIGRAVITY_BRAIN_DIR` / Antigravity brain directory |
| `docs/plans/00-ROADMAP.md` | Replace previous owner handle with `@cc4i` |
| `docs/plans/001-initial-mvp.md` | Convert workstation `file://` link to relative link and replace non-public model names |
| `docs/plans/2026-12-09-adopt-sdlc-v1-1-plan.md` | Replace previous `approved_by` handle with `@cc4i`, remove removed allowlist notes, transition `C1` (`approved`) -> `C2` (`shipped: <C1>`) |
| `docs/reviews/2026-12-09-adopt-sdlc-v1-1-review.md` | Replace previous sign-off handle with `@cc4i`, update historical commit SHA note to match `C1` baseline |

---

## 4. Alternatives Considered & Trade-Offs

1. **Single 1-Commit Orphan Squash**: Squashing everything into 1 commit fails SDLC gates because `docs/FEATURE-MAP.md` (`Verified against <sha>`) and shipped plan front matter (`shipped: <sha>`) cannot predict their own commit SHA before creation. Rejected in favor of a 2-commit clean baseline (`C1` implementation + `C2` SHA stamp) so all local and CI reachability checks pass with zero leaked history.
2. **`git filter-repo` History Rewrite**: Rewriting the existing 15 commits would preserve fragmented development commits and require scrubbing multiple commit messages and deleted log blobs across branches. Rejected in favor of a clean 2-commit baseline that eliminates historical noise and simplifies public verification.
3. **Renaming the Non-Public Adapter Under a Generic Flag**: Keeping a third vendor-specific binary adapter with custom transcript flags duplicates `CommandTemplateAdapter` functionality and retains unnecessary surface area. Rejected because `CommandTemplateAdapter` already handles arbitrary CLI tools cleanly via `matrix.json`.

---

## 5. Risks, Failure Modes & Mitigations

| Risk / Failure Mode | Impact | Mitigation |
| :--- | :--- | :--- |
| SHA stamp mismatch after creating orphan `main` | `check_docs_chain.py` or `check_feature_map.py` fails in CI | Use deterministic 2-commit baseline (`C1` code/docs, `C2` stamps `C1` SHA and regenerates `docs/INDEX.md`) and run `make verify` after `C2` |
| Illustrative repo-rooted backtick paths or `Python 3.X` text in `README.md` | `check_agents_md.py` fails `make verify` | Ensure every backticked repo path in `README.md` resolves on disk (or uses placeholder prefixes) and keep Python version text aligned with `>=3.10` |
| Legacy token left in tracked files or docs | `agent_surfaces.py` Rule 8 fails | Run `python3 .sdlc/scripts/agent_surfaces.py check` and repo-wide grep across all tracked files before finalizing |
| Adding `pyproject.toml` triggers `ruff` / `pytest` paths in `verify.sh` | Lint or test failures if environment differs | Run full `make verify` with `pyproject.toml` present and keep codebase clean under Ruff `py310` rules |
| Untracking `.evals/` accidentally deletes local benchmark results | Data loss for maintainer | Use `git rm -r --cached .evals/` exclusively after adding `.eval/` and `.evals/` to `.gitignore` |
| Premature force-push to `origin` before user inspection | Irreversible remote rewrite before sign-off | Keep history rewrite local or strictly gated behind explicit human confirmation |

---

## 6. Policy, Security & Quality Constraints

- [x] **Zero Secrets & Confidentiality Leaks**: Zero API keys, corporate emails, local workstation home paths, private repo artifacts, or non-public codenames in any tracked file or git history commit.
- [x] **Private Eval Isolation**: `.eval/` and `.evals/` are gitignored and never committed; local disk files remain untouched.
- [x] **Anti-Gaming Isolation**: `test_patch.diff` is applied only after agent completion and after pre-test diff churn measurement.
- [x] **Subprocess Safety**: All CLI invocations execute via argument lists (`shell=False`).
- [x] **Zero External Runtime Dependencies**: `pyproject.toml` declares `dependencies = []` and uses Python 3.10+ stdlib only.

---

## 7. Adversarial Review & Sign-Off

- **Spec Gate Verdict**: [x] PASSED by `adversarial-review` (stateless Goldfish review; bounded max 2 passes)
- **Sign-off**: [x] Approved by @cc4i on 2026-12-10
- **Ready for Stage 2b (Plan)**: `docs/plans/2026-12-10-public-release-hardening-plan.md`
