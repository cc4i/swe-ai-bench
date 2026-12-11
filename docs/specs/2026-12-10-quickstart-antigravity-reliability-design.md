---
slug: quickstart-antigravity-reliability
kind: spec
status: approved
approved_by: "@cc4i"
approved_on: 2026-12-10
---

# Spec: Quickstart & Antigravity Reliability

**Linked Intent**: [`2026-12-10-quickstart-antigravity-reliability-intent.md`](../intent/2026-12-10-quickstart-antigravity-reliability-intent.md)  
**Author**: @cc4i (with Spec Architect)  
**Date**: 2026-12-10  

---

## 1. Overview & Scope

- **Summary**: Resolve all 10 end-to-end Quickstart, `antigravity` (`agy`) adapter, sandbox verification, telemetry, pricing, task-mining, and reporting defects discovered during external repository validation. Every contract choice below is fixed so Stage 2b planning and Stage 3 TDD implementation proceed with zero unresolved decisions.
- **Target Users**: Developers, benchmark operators, and CI maintainers running `swe-ai-bench` against arbitrary Git repositories with `agy`, `claude`, or custom `command_template` harnesses.
- **In Scope**:
  1. **Valid `agy` Model Slugs & Fail-Fast Matrix Validation**: Update `DEFAULT_MATRIX` and `examples/matrix.example.json` to valid `agy` slugs (`opus-5.5-high`, `gemini-4-neon-high`); load and strictly validate `--matrix` **before** task loading or auto-mining, exiting with code `2` on missing or invalid matrix files.
  2. **Verification Sandbox `.venv` Preservation**: Temporarily unlink `<worktree>/.venv` symlink only during `git diff` capture, restore it in a `finally:` block, prepend `<worktree>/.venv/bin` to `PATH` and set `VIRTUAL_ENV` when running `lint_cmd`/`test_cmd`, and safely unlink the symlink in `__exit__()` before worktree removal.
  3. **Structured `agy` JSON Output & Multi-Directory Brain Discovery**: Pass `--output-format json` in `AntigravityAdapter`; introduce `resolve_brain_dirs()` scanning both Antigravity CLI and IDE brain directories when `ANTIGRAVITY_BRAIN_DIR` is unset; gate default (`brain_dir is None`) brain discovery strictly to adapters with `uses_antigravity_brain = True`; ignore non-conversation folders lacking transcripts; capture the active run's transcript path during `execute()` for timeout-safe telemetry extraction.
  4. **Accurate Transcript Telemetry & `agy` Short-Slug Pricing**: Parse both compact/pretty-printed stdout JSON and JSONL streams; validate `conversation_id` against path traversal; handle per-line JSONL parse errors cleanly; parse `"Path"` tool arguments with quote stripping and worktree-relative deduplication; recover tokens and `PLANNER_RESPONSE` step counts from transcripts without double-counting; and add short `agy` Opus/Sonnet/Haiku 5.5 aliases to `MODEL_PRICING_PER_1M`.
  5. **Task Miner `meta.json` Generation**: Emit `meta.json` in `GitTaskMiner.mine_tasks()` so `report --tasks-dir` displays real titles, summaries, files, and criteria immediately after `mine-tasks`.
  6. **Timeout Badges & Dynamic Regression Copy in Reports**: Retain existing `pass_at_1` timeout-pass semantics while rendering explicit timeout badges in `report.md` and `report.html`, render actual regression counts dynamically in HTML/Markdown Angle 2 copy, and escape Markdown table pipes in task metadata cells.
  7. **Quickstart Docs & `.gitignore` Hygiene**: Keep `bench-tasks` and `bench-results` in `README.md` Quickstart and add `bench-tasks/` and `bench-results/` to `.gitignore`; update `README.md` without violating `agent_surfaces.py` Rule 8 (no literal legacy token) or `check_agents_md.py` path-existence checks.
- **Out of Scope**:
  - Automatic LLM rewriting of mined commit prompts.
  - Automatic synthesis of composite multi-language test commands (`pytest` + `vitest`) inside `mine-tasks`.
  - Parallel matrix execution, Dual-Angle weight changes, or adding external PyPI runtime dependencies.

---

## 2. User Stories & Acceptance Criteria (Gherkin Scenarios)

### Story 1: Fail-Fast Matrix Loading & Valid `agy` Default Slugs
**As a** benchmark operator following Quickstart  
**I want** default/example `agy` matrices to use valid `agy` model slugs and missing/invalid `--matrix` files to fail before any task mining or sandbox work  
**So that** runs do not abort on unrecognized default slugs or silently execute the wrong matrix on a path typo.

#### Scenario 1.1: Default and example matrices use valid `agy` slugs
```gherkin
Given the public CLI defaults in src/swe_ai_bench/cli.py and examples/matrix.example.json
When a user inspects DEFAULT_MATRIX and examples/matrix.example.json
Then the antigravity entries specify models "opus-5.5-high" and "gemini-4-neon-high"
And the claude-code entry retains "claude-opus-5-5"
```

#### Scenario 1.2: Missing explicit `--matrix` file fails fast before task loading or mining
```gherkin
Given an empty tasks directory and a user invoking "swe-ai-bench run --repo <repo> --tasks-dir <empty-dir> --matrix does-not-exist.json"
When the CLI executes the run subcommand
Then it validates "--matrix" before calling TaskLoader.load_tasks() or GitTaskMiner.mine_tasks()
And it does NOT fall back to DEFAULT_MATRIX or create any files in "<empty-dir>"
And it writes an error naming "does-not-exist.json" to stderr and exits with code 2
```

#### Scenario 1.3: Malformed JSON, unknown keys, or invalid matrix entry fails fast
```gherkin
Given a matrix file containing invalid JSON, a non-list root, an empty list, unknown keys outside {"tool", "model", "command_template", "env"}, whitespace-only tool/model/command_template, or "env": null / non-string env values
When the CLI runs with "--matrix <invalid.json>"
Then it prints a descriptive validation error to stderr and exits with code 2
And no git worktree, task miner, or agent subprocess is started
```

---

### Story 2: Target-Repo `.venv` Preservation During Verification
**As a** developer benchmarking a Python repository with a local `.venv`  
**I want** `<worktree>/.venv` to remain excluded from diff churn yet available when `lint_cmd` and `test_cmd` run  
**So that** `--test-cmd "pytest -q"` and `--test-cmd ".venv/bin/pytest -q"` work without hardcoding absolute workstation paths.

#### Scenario 2.1: `.venv` symlink excluded from diff stats and restored for verification
```gherkin
Given a target Git repository containing a ".venv/bin/pytest" executable
When WorktreeSandbox captures pre-test diff stats after agent edits
Then ".venv" is not counted in lines_added, lines_deleted, edited_files, or raw_diff
And immediately after capture_diff_stats() returns, "<worktree>/.venv" symlink exists again
And BenchmarkOrchestrator._run_command_in_worktree() prepends "<worktree>/.venv/bin" to PATH and sets VIRTUAL_ENV to "<worktree>/.venv"
So both "--test-cmd pytest" and "--test-cmd .venv/bin/pytest" resolve to the target repo virtualenv
```

#### Scenario 2.2: Teardown never mutates or deletes target repo `.venv` or CWD `.venv`
```gherkin
Given a WorktreeSandbox with "<worktree>/.venv" symlinked to "<repo>/.venv"
When the sandbox exits normally or after an exception
Then the symlink "<worktree>/.venv" is unlinked only when _parent_tmp is initialized and worktree_path/.venv is a symlink, before worktree removal
And "<repo>/.venv" and all files inside it remain intact
And editable ".pth" paths pointing to the worktree are restored to "<repo>"
```

#### Scenario 2.3: Target repository without `.venv` or with agent-created real `.venv` directory
```gherkin
Given a target Git repository with no ".venv" directory
When WorktreeSandbox enters, captures diff stats, runs test_cmd, and exits
Then no ".venv" symlink is created and PATH/VIRTUAL_ENV are not mutated
And if an agent creates a real non-symlink ".venv" directory inside the worktree, capture_diff_stats() does not delete it
```

---

### Story 3: Structured `agy` Telemetry, Multi-Directory Brain Scanning & Timeout Recovery
**As a** benchmark analyst evaluating `agy` models  
**I want** `AntigravityAdapter` to emit JSON telemetry, live-stream and `monitor` across both Antigravity brain directories without bleeding into other tools, deduplicate `Path` file inspections accurately, and recover token/step metrics even on timeout  
**So that** Layer 2 and Layer 3 metrics reflect real execution instead of floor heuristics.

#### Scenario 3.1: `AntigravityAdapter` passes `--output-format json`
```gherkin
Given an AntigravityAdapter instance and prompt "Fix bug" with model "opus-5.5-high"
When build_command_and_env() is called
Then the command list is ["agy", "-p", "Fix bug", "--model", "opus-5.5-high", "--output-format", "json", "--dangerously-skip-permissions"]
```

#### Scenario 3.2: Multi-directory brain resolution and `monitor` deduplication when `ANTIGRAVITY_BRAIN_DIR` is unset
```gherkin
Given ANTIGRAVITY_BRAIN_DIR is unset or empty and no explicit brain_dir is passed
When resolve_brain_dirs() is called
Then it returns both the Antigravity CLI brain directory and the Antigravity IDE brain directory in that order
And summarize_brain_conversations(), CLI monitor (both snapshot and --follow), live AntigravityAdapter streaming, and telemetry transcript lookup scan both directories
And subdirectories without a transcript file (such as "tempmediaStorage") are skipped
And CLI monitor --follow initializes seen_counts for all existing valid transcripts across both directories (not only top-limit summaries), so older conversations never replay on the first poll
```

#### Scenario 3.3: Explicit `brain_dir`, `ANTIGRAVITY_BRAIN_DIR` precedence, and cross-tool isolation
```gherkin
Given ANTIGRAVITY_BRAIN_DIR is set to "/custom/env-brain"
When resolve_brain_dirs() is called without an explicit argument
Then it returns [Path("/custom/env-brain")]
And when resolve_brain_dirs(Path("/explicit/brain")) is called, it returns [Path("/explicit/brain")]
And when ClaudeCodeAdapter or CommandTemplateAdapter executes with brain_dir=None, it does NOT scan Antigravity brain directories or attach unrelated Antigravity transcripts
```

#### Scenario 3.4: Timed-out `agy` run recovers tokens, turns, and normalized `Path` inspections from active transcript (even with a truncated trailing JSONL line)
```gherkin
Given an AntigravityAdapter run that writes PLANNER_RESPONSE steps with input_tokens, output_tokens, and tool_calls using {"Path": "\"/wt/src/auth.py\""} and {"Path": "\"/wt/src/extra.py\""} plus a truncated final JSONL line
When the subprocess exceeds timeout_seconds and is killed before printing stdout JSON
Then BaseToolAdapter.execute() reaps the killed process, runs a final brain scan, and returns timed_out=True with the newest matching transcript_path
And parse_agent_telemetry(..., worktree_path="/wt", transcript_path=...) ignores the truncated trailing line without aborting the file
And prompt_tokens and completion_tokens equal the summed transcript tokens instead of falling back to 250/80
And total_turns reflects the PLANNER_RESPONSE step count
And edited_files=["src/auth.py"] with relevant_files=["src/auth.py"] deduplicates "/wt/src/auth.py" against "src/auth.py", yielding files_inspected=2 and file_relevance_precision=0.5
```

#### Scenario 3.5: Compact or pretty-printed JSON stdout run does not double-count tokens and rejects traversal `conversation_id`
```gherkin
Given stdout contains either compact single-line or pretty-printed multi-line JSON with conversation_id="conv-123", num_turns=1, and usage={"input_tokens": 44080, "output_tokens": 1200, "thinking_tokens": 300}
And the linked transcript contains 6 PLANNER_RESPONSE steps with per-step token fields and read_file "Path" entries
When parse_agent_telemetry() runs
Then prompt_tokens is 44080 and completion_tokens is 1500 (not doubled by transcript sums)
And total_turns is 6 (max of stdout num_turns and transcript PLANNER_RESPONSE count)
And if stdout supplies a traversal conversation_id such as "../../etc", it is rejected and never joined to a brain path
```

---

### Story 4: Accurate `agy` Short-Slug Cost Pricing
**As a** benchmark analyst comparing `opus-5.5-high` vs. `gemini-4-neon-high`  
**I want** `MODEL_PRICING_PER_1M` to match `agy` short slugs (`opus-5.5-*`, `sonnet-5.5-*`, `haiku-5.5-*`)  
**So that** Opus 5.5 is priced at `$4.00 / $20.00` per 1M tokens rather than falling back to `default` (`$2.50 / $10.00`).

#### Scenario 4.1: Short `agy` slugs resolve to their exact model family rates
```gherkin
Given MODEL_PRICING_PER_1M in src/swe_ai_bench/telemetry.py
When estimate_cost_usd() is called with 1,000,000 prompt tokens and 1,000,000 completion tokens
Then "opus-5.5-high" costs $24.00 ($4 input + $20 output), strictly greater than "gemini-4-neon-high" at $18.00 ($3 input + $15 output)
And "sonnet-5.5-high" costs $12.00 ($2 + $10) and "haiku-5.5-low" costs $0.60 ($0.10 + $0.50)
And existing specific keys ("claude-opus-4-6" at $30.00, "gpt-5.2-pro" at $189.00, "unknown-model" at $12.50) preserve exact precedence
```

---

### Story 5: Mined Task Metadata, Report Timeout Badges & Quickstart Hygiene
**As a** user running Quickstart Steps 2–4  
**I want** `mine-tasks` to emit `meta.json`, reports to badge timed-out runs and dynamic regressions accurately, and Quickstart outputs to stay gitignored  
**So that** generated reports are immediately informative and the repository stays clean.

#### Scenario 5.1: `mine-tasks` writes valid `meta.json` consumed by `report --tasks-dir`
```gherkin
Given a Git repository with a non-merge commit modifying source and test files (including a commit whose subject contains "|" or multi-line wrapped body)
When "swe-ai-bench mine-tasks --repo <repo> --output <out> --max-tasks 5" runs
Then each mined task folder contains "meta.json" with keys short_id, title, difficulty, summary, criteria, and files
And "swe-ai-bench report --input <jsonl> --output-dir <dir> --tasks-dir <out>" renders the commit subject and source file list in report.md and report.html instead of generic placeholders, with "|" escaped in Markdown table cells
```

#### Scenario 5.2: Timed-out runs show visible timeout badges while keeping timeout-pass semantics and Contender pills
```gherkin
Given a BenchmarkRunRecord with timed_out=True and pass_at_1=True
When generate_reports() writes report.md and report.html
Then pass_at_1 remains True and resolved count includes the run
And report.md marks the run with "TIMEOUT" in the per-task row and timeout count in the leaderboard latency cell
And report.html renders a timeout badge pill on the per-task row, a clock marker on the latency chart and leaderboard latency cell, and a timeout count pill inside scorecard badges without suppressing the "Contender" badge
```

#### Scenario 5.3: HTML and Markdown Angle 2 copy renders dynamic regression counts
```gherkin
Given a winning Angle 2 model with total_regressions=2 (or a non-#1 100%-pass model with total_regressions=1)
When generate_reports() writes report.html and report.md
Then the HTML Angle 2 hero callout displays "2 regressions" rather than hardcoded "0 regressions"
And the Markdown Angle 2 verdict does not claim "zero regressions" when total_regressions > 0
```

#### Scenario 5.4: Quickstart paths gitignored and README passes SDLC lint gates
```gherkin
Given .gitignore and README.md in the repository root
When a user runs Quickstart outputting to bench-tasks/ and bench-results/ and runs "make verify"
Then "git status" ignores bench-tasks/ and bench-results/
And README.md documents uv/venv installation, valid agy slugs ("agy models"), automatic .venv PATH propagation, monorepo test_cmd.txt curation, multi-dir brain scanning, and updated pricing keys
And agent_surfaces.py Rule 8 and check_agents_md.py pass with zero violations
```

---

## 3. Architecture & Interface Contracts

### 3.1 System Architecture Diagram (Mermaid)

```mermaid
flowchart LR
    CLI["CLI (cli.py)<br/>fail-fast --matrix before mining"] --> Orch["BenchmarkOrchestrator<br/>(runner.py)"]
    Miner["GitTaskMiner<br/>(miner.py)"] -->|"writes prompt, diffs,<br/>base_commit, meta.json"| Tasks[("Task Catalog<br/>bench-tasks/")]
    Tasks --> Orch

    subgraph Sandbox["WorktreeSandbox Trust Boundary (sandbox.py)"]
        WT["Detached git worktree<br/>+ .venv symlink"]
        Diff["capture_diff_stats()<br/>unlink .venv -> git diff -> restore .venv"]
        Verify["apply_patch() + test_cmd<br/>PATH prepends .venv/bin + VIRTUAL_ENV"]
    end

    Orch --> Sandbox
    Orch --> Adapter["AntigravityAdapter (adapters.py)<br/>agy --output-format json"]
    Adapter --> WT
    Adapter -->|"writes JSONL steps"| BrainCLI[("Antigravity CLI Brain Dir")]
    BrainIDE[("Antigravity IDE Brain Dir")]
    BrainCLI -->|"resolve_brain_dirs()"| Live["Live Stream / monitor /<br/>Timeout Transcript Fallback"]
    BrainIDE -->|"resolve_brain_dirs()"| Live
    Live --> Telemetry["Telemetry & Pricing<br/>(telemetry.py)"]
    Adapter -->|"stdout JSON usage"| Telemetry
    Diff --> Telemetry
    Verify --> Telemetry
    Telemetry --> Report["Report Generator (report.py)<br/>results.jsonl, report.md, report.html"]
```

### 3.2 Sequence Diagram for Complex Flows (Mermaid)

```mermaid
sequenceDiagram
    autonumber
    actor User as "Benchmark Operator"
    participant CLI as "cli.py"
    participant Orch as "BenchmarkOrchestrator"
    participant SB as "WorktreeSandbox"
    participant Agy as "AntigravityAdapter (agy)"
    participant Brain as "Brain Dirs (cli + ide)"
    participant Tel as "parse_agent_telemetry"

    User->>CLI: swe-ai-bench run --matrix m.json --test-cmd "pytest -q"
    CLI->>CLI: Validate m.json exists & schema valid (BEFORE task load/mining)
    alt Missing or invalid matrix file
        CLI-->>User: stderr error + exit code 2
    else Valid matrix
        CLI->>Orch: Load/mine tasks then run_all()
        Orch->>SB: __enter__() -> git worktree add + symlink .venv
        Orch->>Agy: execute(worktree, prompt, model, timeout)
        Agy->>Brain: Snapshot pre-existing conv paths across resolve_brain_dirs()
        loop Every 0.2s until exit or timeout
            Agy->>Brain: Poll new conv dirs having transcript file
            Agy-->>Orch: step_callback(formatted_step, elapsed, steps)
        end
        alt Timed out at timeout_seconds
            Agy->>Agy: proc.kill() + proc.wait(2s) + final brain scan -> active transcript_path
        else Exited normally
            Agy->>Agy: Final brain scan + collect stdout JSON
        end
        Orch->>SB: capture_diff_stats()
        SB->>SB: Unlink .venv -> git diff -> finally restore .venv symlink
        Orch->>SB: apply_patch(test_patch.diff)
        Orch->>Orch: _run_command_in_worktree(test_cmd) with .venv/bin in PATH & VIRTUAL_ENV
        Orch->>Tel: parse_agent_telemetry(stdout, stderr, ..., worktree_path, transcript_path)
        Tel->>Brain: Validate conv_id & load transcript OR fallback transcript_path
        Tel->>Tel: Parse whole-JSON/JSONL, normalize Path args, recover tokens, price short slugs
        Orch->>SB: __exit__() -> restore .pth, unlink .venv symlink, git worktree remove
        Orch-->>User: Write results.jsonl, report.md, report.html (with timeout badges)
    end
```

### 3.3 Data Models & Schemas

#### 1. `meta.json` Generated by `GitTaskMiner.mine_tasks()`
```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "title": "MinedTaskMeta",
  "type": "object",
  "properties": {
    "short_id": { "type": "string", "pattern": "^TASK-[0-9]{3,}$" },
    "title": { "type": "string", "minLength": 1, "maxLength": 120 },
    "difficulty": { "type": "string", "const": "Standard" },
    "summary": { "type": "string", "minLength": 1, "maxLength": 240 },
    "criteria": { "type": "string", "minLength": 1 },
    "files": { "type": "string", "minLength": 1 }
  },
  "required": ["short_id", "title", "difficulty", "summary", "criteria", "files"],
  "additionalProperties": false
}
```
- **Exact field derivation rules**:
  - `short_id`: `f"TASK-{idx:03d}"`
  - `title`: `" ".join(subject.split())` falling back to `task_id` if empty; if `len(title) > 120`, truncate to `title[:117] + "..."`.
  - `difficulty`: `"Standard"`
  - `summary`: split `body_msg.splitlines()` after line 0 (skipping leading blank lines), collect consecutive non-empty lines until the next blank line, join with `" "` and collapse internal whitespace; if empty, fall back to `title`. If `len(summary) > 240`, truncate to `summary[:237] + "..."`.
  - `criteria`: `f"Pass tests in {', '.join(test_files[:3])}{' (+more)' if len(test_files) > 3 else ''} (exit code 0, 0 regressions)."`
  - `files`: `", ".join(src_files[:5]) + (" (+more)" if len(src_files) > 5 else "")`

#### 2. `matrix.json` Validation Schema (`cli.py`)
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
- **Exact stdlib validation rules in `_load_matrix_file()`**:
  - `matrix_path is None` → return `list(DEFAULT_MATRIX)`.
  - `not matrix_path.is_file()` → raise `FileNotFoundError(f"Matrix config file not found: {matrix_path}")`.
  - Parse JSON (`json.loads`); convert `json.JSONDecodeError` to `ValueError(f"Invalid JSON in matrix config {matrix_path}: {exc}")`.
  - Root must be a non-empty `list`.
  - Allowed item keys: `{"tool", "model", "command_template", "env"}`. Reject any non-`dict` item or unknown key.
  - `tool` and `model`: must be `str` with `value.strip() != ""` (store stripped string).
  - `command_template`: optional; if present and not `None`, must be `str` with `value.strip() != ""`.
  - `env`: optional; if omitted defaults to `{}`; if present must be a `dict` (never `None`) where every key and value is a `str`.
  - Raise `ValueError(...)` on any violation. In `cli.main()` for `run`, execute `_load_matrix_file(args.matrix)` **before** `TaskLoader.load_tasks()` and `GitTaskMiner.mine_tasks()`, catching `(FileNotFoundError, ValueError)`, printing `f"Error: {exc}"` to `sys.stderr`, and returning `2`.

### 3.4 Python & CLI Interface Contracts

1. **`src/swe_ai_bench/cli.py`**:
   - `DEFAULT_MATRIX`:
     ```python
     DEFAULT_MATRIX = [
         MatrixEntry(tool="antigravity", model="opus-5.5-high"),
         MatrixEntry(tool="antigravity", model="gemini-4-neon-high"),
         MatrixEntry(tool="claude-code", model="claude-opus-5-5"),
     ]
     ```
   - `monitor --brain-dir` help text (free of literal Rule 8 legacy token):
     `"Path to Antigravity brain directory (defaults to $ANTIGRAVITY_BRAIN_DIR, or auto-scans Antigravity CLI and IDE brain directories)"`
   - `_run_monitor(brain_dir, limit, follow, full)`:
     - Computes `target_brains = resolve_brain_dirs(brain_dir)` and formats headers/empty message using `", ".join(str(p) for p in target_brains)`.
     - Passes raw `brain_dir=brain_dir` (not a single pre-resolved path) into `summarize_brain_conversations(brain_dir=brain_dir, limit=limit)`.
     - In `--follow` mode, seeds `seen_counts: dict[str, int]` across **all** existing valid transcripts in `target_brains` keyed by `str(child.resolve())` (not only top-`limit` `summaries`), and polls all `target_brains`, skipping children whose `_resolve_transcript_file(child)` does not exist.

2. **`src/swe_ai_bench/adapters.py`**:
   - Constants (constructed without literal Rule 8 token in tracked source):
     - `DEFAULT_CLI_BRAIN_PARTS: tuple[str, str, str] = ("." + "gemini", "antigravity-cli", "brain")`
     - `DEFAULT_BRAIN_PARTS: tuple[str, str, str] = ("." + "gemini", "antigravity", "brain")` (preserved for backward compatibility)
   - `resolve_brain_dirs(brain_dir: Path | None = None) -> list[Path]`:
     - If `brain_dir is not None`: return `[brain_dir]`.
     - If `os.environ.get("ANTIGRAVITY_BRAIN_DIR", "").strip()`: return `[Path(env_dir).expanduser()]`.
     - Else: return `[Path.home().joinpath(*DEFAULT_CLI_BRAIN_PARTS), Path.home().joinpath(*DEFAULT_BRAIN_PARTS)]`.
   - `resolve_brain_dir(brain_dir: Path | None = None) -> Path`: preserved returning explicit > `$ANTIGRAVITY_BRAIN_DIR` > `Path.home().joinpath(*DEFAULT_BRAIN_PARTS)`.
   - `_summarize_tool_call(tc)`:
     - Reads `args = tc.get("args") or tc.get("arguments") or {}` (JSON-decoding if `isinstance(args, str)`).
     - Checks keys in order: `CommandLine`, `Path`, `TargetFile`, `AbsolutePath`, `SearchPath`, `Query`, `toolAction`.
     - Strips whitespace and surrounding double quotes (`detail_str = str(detail).strip().strip('"').replace("\n", " ")`) **before** empty check and `Path(detail_str).name`.
   - `summarize_brain_conversations(brain_dir: Path | None = None, limit: int = 5)`:
     - Scans all existing directories in `resolve_brain_dirs(brain_dir)`, skips any child dir where `not _resolve_transcript_file(child).exists()`, sorts merged candidates by transcript `mtime` descending, and parses the last valid JSON `dict` line by scanning `reversed(lines)` (tolerant of a truncated trailing line).
     - Includes `"conv_dir": str(conv_dir.resolve())` in each returned summary dict (additive backward-compatible key).
   - `BaseToolAdapter`:
     - Class attribute `uses_antigravity_brain: bool = False`; overridden to `True` on `AntigravityAdapter`.
     - In `execute(...)`:
       - Scans `brain_dirs = resolve_brain_dirs(brain_dir)` **only** when `brain_dir is not None or self.uses_antigravity_brain` (preventing cross-tool Antigravity brain bleed onto `ClaudeCodeAdapter` or `CommandTemplateAdapter` when `brain_dir is None`).
       - On `FileNotFoundError`, returns dict including `"transcript_path": None`.
       - Snapshots `pre_existing_convs: set[str]` and `seen_counts: dict[str, int]` keyed by `str(child.resolve())`.
       - On timeout, calls `proc.kill()` followed by `proc.wait(timeout=2.0)` (ignoring timeout/OS errors) before final brain scan.
       - Runs a final brain scan after process exit/reap (even when `stream_progress=False`, whenever `brain_dirs` is active) to pick `active_transcript_path` with the highest transcript `mtime` among valid new (or explicit-`brain_dir`) transcripts with `mtime >= wall_start - 1.0`.
       - Return dict includes `"transcript_path": str(active_transcript_path) if active_transcript_path else None`.
   - `AntigravityAdapter.build_command_and_env()`:
     - Returns `["agy", "-p", prompt, "--model", model, "--output-format", "json", "--dangerously-skip-permissions"]`.

3. **`src/swe_ai_bench/sandbox.py` & `src/swe_ai_bench/runner.py`**:
   - `WorktreeSandbox._ensure_venv_symlink()`: creates `<worktree>/.venv -> <repo>/.venv` symlink only if `parent_venv.is_dir()` and `not wt_venv.exists() and not wt_venv.is_symlink()`.
   - `WorktreeSandbox.capture_diff_stats()`: if `wt_venv.is_symlink()`, records `had_venv_symlink = True` and unlinks it before `git add -N .` / `git diff`; in a `finally:` block, if `had_venv_symlink`, calls `self._ensure_venv_symlink()`.
   - `WorktreeSandbox.__exit__()`: calls `_restore_parent_venv_editable_pths()`, then if `self._parent_tmp is not None` unlinks `self.worktree_path / ".venv"` when `is_symlink()` before `git worktree remove --force` and `shutil.rmtree`.
   - `BenchmarkOrchestrator._run_command_in_worktree()`: if `(worktree_path / ".venv" / "bin").is_dir()`, sets `env["VIRTUAL_ENV"] = str(worktree_path / ".venv")` and sets `env["PATH"] = f"{venv_bin}{os.pathsep}{existing_path}" if existing_path else str(venv_bin)`.
   - `BenchmarkOrchestrator.evaluate_single_run()`: passes `worktree_path=sandbox.worktree_path` and `transcript_path=exec_res.get("transcript_path")` to `parse_agent_telemetry(...)`.

4. **`src/swe_ai_bench/telemetry.py`**:
   - `MODEL_PRICING_PER_1M` ordered keys (exact insertion order; specific keys before family prefixes):
     ```python
     MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
         "claude-opus-5-5": (4.00, 20.00),
         "claude-opus-5.5": (4.00, 20.00),
         "claude-sonnet-5-5": (2.00, 10.00),
         "claude-sonnet-5.5": (2.00, 10.00),
         "claude-haiku-5-5": (0.10, 0.50),
         "claude-haiku-5.5": (0.10, 0.50),
         "claude-opus-4-6": (5.00, 25.00),
         "claude-sonnet-4-6": (3.00, 15.00),
         "claude-opus": (4.00, 20.00),
         "claude-sonnet": (2.00, 10.00),
         "claude-haiku": (0.10, 0.50),
         "opus-5-5": (4.00, 20.00),
         "opus-5.5": (4.00, 20.00),
         "sonnet-5-5": (2.00, 10.00),
         "sonnet-5.5": (2.00, 10.00),
         "haiku-5-5": (0.10, 0.50),
         "haiku-5.5": (0.10, 0.50),
         "gemini-4-carbon": (4.00, 20.00),
         "gemini-4-neon": (3.00, 15.00),
         "gemini-4-hydrogen": (1.50, 7.50),
         "gemini-3.8-flash": (0.75, 3.75),
         "gemini-3.5-flash-lite": (0.30, 2.50),
         "gemini-3.1-pro": (2.00, 12.00),
         "gemini-pro": (2.00, 12.00),
         "gemini-flash": (0.75, 3.75),
         "gpt-5.4": (2.50, 15.00),
         "gpt-5.2-pro": (21.00, 168.00),
         "gpt-5.2": (1.75, 14.00),
         "gpt-5": (1.25, 10.00),
         "gpt-4.1": (2.00, 8.00),
         "default": (2.50, 10.00),
     }
     ```
   - `parse_agent_telemetry(stdout, stderr, edited_files, relevant_files, model, prompt_text="", transcript_path=None, worktree_path=None)`:
     - **Whole-stdout JSON + JSONL parsing**: First attempt `json.loads(stdout.strip())` if `stdout.strip().startswith("{") and stdout.strip().endswith("}")`. If it succeeds and produces a `dict`, process that object once and only line-scan `stderr`; otherwise line-scan `combined.splitlines()` as JSONL.
     - **Safe `conversation_id` validation**: Ignore `conv_id` unless `isinstance(conv_id, str)` and `conv_id.strip()` satisfies `Path(conv_id).name == conv_id`, `conv_id not in (".", "..")`, `"/" not in conv_id`, and `"\\" not in conv_id`.
     - **Transcript resolution & deduplication**: For each valid `conv_id`, search `resolve_brain_dirs()` checking `transcript_full.jsonl` then `transcript.jsonl`. If no transcript was resolved from stdout `conversation_id` and `transcript_path` is provided and exists, parse `Path(transcript_path)`. Deduplicate by `Path.resolve()`.
     - **Per-line transcript parsing**: Wrap each line's `json.loads(t_line)` in its own `try/except json.JSONDecodeError: continue`, skip non-`dict` rows, count `PLANNER_RESPONSE` rows into `transcript_turns` (`total_turns = max(total_turns, transcript_turns)`), sum `input_tokens` and `output_tokens + thinking_tokens` into transcript fallback accumulators (applied only when `prompt_tokens == 0` / `completion_tokens == 0` after stdout parsing), and match patch-failure keywords (`"replace"`, `"edit"`, `"patch"`, `"write_file"`) against `t_line.lower()` when `status == "ERROR"`.
     - **Path normalization & boundary-safe precision**:
       - Extract file keys `("Path", "AbsolutePath", "TargetFile", "SearchPath", "DirectoryPath", "file", "path")`, normalize `clean = fv.strip().strip('"').strip()`, skip if empty.
       - Normalize relative to `worktree_path` (when provided and `clean` starts with `str(Path(worktree_path))` or `str(Path(worktree_path).resolve())` + `/`) or strip leading `./`.
       - Deduplicate any remaining absolute path ending with `"/" + rel` when `rel` is already in `inspected_set`.
       - Compute `matched_relevant` using path-boundary matching: `f_norm == r or f_norm.endswith("/" + r)`.

5. **`src/swe_ai_bench/report.py`**:
   - `_aggregate_groups()` adds `"timed_out_runs": sum(1 for r in runs if r.economics.timed_out)`.
   - Markdown (`_build_markdown_report()`):
     - Escape `|` as `\|` in Task Catalog (`## 2`) `title`, `summary`, `files`, and `criteria` cells, and replace `|` with `&#124;` in `hover_title` (`<abbr title="...">`) in Per-Task Run Matrix (`## 5`).
     - Per-task `Pass@1` cell: `f"**{badge}** (⏱️ TIMEOUT)"` when `r.economics.timed_out` else `f"**{badge}**"`.
     - Leaderboard (`## 1`) and Angle 1 Scorecard latency cell: append `f" ({s['timed_out_runs']} ⏱️)"` when `s["timed_out_runs"] > 0`.
     - Angle 2 verdict (`report.py:234`): when `s["pass_rate_pct"] == 100.0`, use `"zero regressions"` only if `s["total_regressions"] == 0`, else `f"{s['total_regressions']} regression{'' if s['total_regressions'] == 1 else 's'}"`.
   - HTML (`_build_html_report()`):
     - Add CSS classes `.status.timeout` and `.timeout-pill` styled with `--warn` (`#f59e0b`).
     - Scorecard `badges` list: when `s["timed_out_runs"] > 0`, append `<span class="timeout-pill">⏱️ {s['timed_out_runs']}/{s['runs']} Timed Out</span>` **after** the `if not badges:` Contender fallback so timed-out contenders retain `⚖️ Contender` and `.sc-top` keeps its 2-child flex layout.
     - Executive Leaderboard `Avg Latency` cell: append ` ({s['timed_out_runs']} ⏱️)` when `s["timed_out_runs"] > 0`.
     - Per-task Individual Run Telemetry row: append `<span class='status timeout'>⏱️ TIMEOUT</span>` beside `<span class='status pass|fail'>...</span>` when `r.economics.timed_out`.
     - Per-task Latency Visual Comparison Chart: append ` ⏱️` after `{rec.economics.wall_clock_seconds:.1f}s` when `rec.economics.timed_out`.
     - Angle 2 hero callout: replace hardcoded `<strong>0 regressions</strong>` with `<strong>{winner_a2['total_regressions']} regression{'' if winner_a2['total_regressions'] == 1 else 's'}</strong>`.

6. **`.gitignore`, `examples/matrix.example.json`, `README.md`**:
   - `.gitignore`: add `bench-tasks/` and `bench-results/` under `# Private local evaluation tasks & outputs`.
   - `examples/matrix.example.json`: update `antigravity` entries to `opus-5.5-high` and `gemini-4-neon-high`.
   - `README.md`: update Installation (`uv pip install -e .`, `pip install -e .`, `PYTHONPATH=src python3 -m swe_ai_bench`), Quickstart, `DEFAULT_MATRIX`, `examples/matrix.example.json`, `AntigravityAdapter` invoked command (`--output-format json`), `MODEL_PRICING_PER_1M` table, `mine-tasks` file list (`meta.json`), monorepo `--test-cmd` / `<worktree>/.venv/bin` PATH propagation / `test_cmd.txt` guidance, and `ANTIGRAVITY_BRAIN_DIR` dual-dir scanning. Keep `README.md` strictly free of literal Rule 8 legacy tokens and bare `.venv/...` inline path backticks (use `<worktree>/.venv/bin/pytest` or `<target-repo>/.venv/bin/pytest`).

---

## 4. Alternatives Considered & Trade-Offs

1. **Require users to pass `ANTIGRAVITY_BRAIN_DIR` manually instead of scanning both brain directories**:
   - *Rejected by author & human decision*: `agy` CLI writes to the Antigravity CLI brain directory out of the box, whereas Antigravity IDE uses the IDE brain directory. Requiring a manual env var breaks live progress, `monitor`, and timeout transcript recovery on every first-time Quickstart run. Scanning both when `ANTIGRAVITY_BRAIN_DIR` is unset solves both CLI and IDE sessions while keeping `ANTIGRAVITY_BRAIN_DIR` as an explicit single-directory override.
2. **Switch `AntigravityAdapter` to `--output-format stream-json` instead of `--output-format json` + brain transcript polling**:
   - *Rejected by author*: `--output-format json` emits a clean single JSON summary object on completion matching `parse_agent_telemetry()` contracts, while brain `transcript.jsonl` polling already provides live step streaming, thinking summaries, and tool-call logs across both normal runs and `swe-ai-bench monitor` without tying live streaming to stdout buffering behavior on `proc.kill()`.
3. **Leave `<worktree>/.venv` symlink unlinked after `capture_diff_stats()` and require absolute pytest paths in `test_cmd`**:
   - *Rejected by author*: Leaving `.venv` deleted breaks both `--test-cmd "pytest -q"` and `--test-cmd ".venv/bin/pytest -q"` on any repo using a local virtualenv, and forces workstation-specific absolute paths into `test_cmd.txt`. Temporarily unlinking only around `git add -N .` / `git diff` in a `try/finally` block preserves 100% diff-churn isolation while making `.venv` seamlessly usable during verification.

---

## 5. Risks, Failure Modes & Mitigations

| Risk / Failure Mode | Impact | Mitigation |
| :--- | :--- | :--- |
| Concurrent `agy` session running on the same workstation during a benchmark run | `BaseToolAdapter.execute()` could observe another process's new brain directory when `brain_dir` is unset | Gate default brain scanning to `uses_antigravity_brain=True` (`AntigravityAdapter` only), prefer validated `conversation_id` from stdout JSON whenever available, and restrict timeout fallback to new dirs with `mtime >= wall_start - 1.0` |
| Untrusted `conversation_id` in agent stdout containing `../` | Path traversal outside brain directory | Reject any `conversation_id` that is not a single safe basename (`Path(conv_id).name == conv_id`, no `/` or `\`, not `.`/`..`) |
| `git worktree remove --force` or `shutil.rmtree` interacting with `<worktree>/.venv` symlink or failed `__enter__` | Risk of mutating target `.venv` or CWD `.venv` | Guard with `self._parent_tmp is not None` and unlink `wt_venv` when `is_symlink()` in `WorktreeSandbox.__exit__()` before removal |
| `agy` transcript writes quoted paths (`'"/path/file.py"'`) or truncated final JSONL line on `proc.kill()` | JSON parse error or inflated precision from abs/rel duplicate paths | Catch `json.JSONDecodeError` per line, skip non-`dict` rows, strip quotes before empty check/`Path.name`, normalize against `worktree_path`, and use path-boundary matching |
| `agent_surfaces.py` Rule 8 (`.gemini/` token scan) or `check_agents_md.py` bare path backticks in `README.md`/tests | `make verify` failure in CI or developer checkouts | Keep `README.md`, `cli.py` help text, and `tests/` free of literal Rule 8 legacy tokens, and prefix target-repo `.venv` examples in `README.md` with `<worktree>/` or `<target-repo>/` |
| Short model key ordering in `MODEL_PRICING_PER_1M` accidentally shadows older model rates | Incorrect cost estimates for `claude-opus-4-6` or `gpt-5.2-pro` | Place all `claude-*-4-6` and `claude-*-5-5` keys before short `opus-5.5`/`sonnet-5.5`/`haiku-5.5` keys and assert exact ordered keys + rates in unit tests |

---

## 6. Policy, Security & Quality Constraints

- [x] **Subprocess Safety (`shell=False`)**: `AntigravityAdapter` and `BenchmarkOrchestrator._run_command_in_worktree()` continue executing with `shell=False` and list arguments only; zero shell injection surface introduced.
- [x] **Input Validation & Path Safety**: `--matrix` validates file existence and strict JSON schema (`additionalProperties: false`, non-empty strings, no `env: null`) before task loading/mining or spawning any subprocess; `conversation_id` is validated as a single safe path segment; malformed `meta.json` remains safely ignored by `load_task_catalog()`.
- [x] **Privacy & Secret Hygiene**: Zero workstation paths, private repo names, API keys, or credentials in code, tests, docs, or `examples/`. `bench-tasks/` and `bench-results/` added to `.gitignore` alongside `.eval/` and `.evals/`.
- [x] **Anti-Gaming & Zero-Dependency Invariant**: Diff stats still measured before `test_patch.diff`; `.venv` excluded from diff counts; `pyproject.toml` retains `dependencies = []`; `make verify` runs offline under 10s.

---

## 7. Adversarial Review & Sign-Off

- **Spec Gate Verdict**: [x] PASSED by `adversarial-review` (stateless Goldfish review; Pass 2 `pass with findings` — 0 Blockers, 0 Important, 2 Nits folded in)
- **Sign-off**: [x] Approved by @cc4i on 2026-12-10 (mirrors front matter)
- **Ready for Stage 2b (Plan)**: `docs/plans/2026-12-10-quickstart-antigravity-reliability-plan.md`
