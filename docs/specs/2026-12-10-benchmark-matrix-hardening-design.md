---
slug: benchmark-matrix-hardening
kind: spec
status: approved
approved_by: "@cc4i"
approved_on: 2026-12-10
---

# Spec: Benchmark Matrix Hardening

**Linked Intent**: [`2026-12-10-benchmark-matrix-hardening-intent.md`](../intent/2026-12-10-benchmark-matrix-hardening-intent.md)  
**Author**: @cc4i (with Spec Architect)  
**Date**: 2026-12-10  

---

## 1. Overview & Scope
*Functional and technical design derived from the accepted Stage 1 intent covering all P0 integrity/fairness fixes, all P1 statistical/economics/polyglot/reporting upgrades, and bounded parallel matrix execution (`--concurrency N`).*

- **Summary**: Harden the `swe-ai-bench` matrix execution harness (`sandbox.py`, `adapters.py`, `models.py`, `telemetry.py`, `runner.py`, `report.py`, `cli.py`, and `examples/matrix*.json`) to eliminate future-commit Git history leakage, broken custom prompt argument splitting, cross-tool telemetry asymmetry, cohort scoring distortions, heuristic regression counts, orphaned timeout processes, and serial execution bottlenecks. Every schema field, CLI flag, normalization formula, concurrency lock invariant, and backward-compatibility rule is fixed below so Stage 2b planning and Stage 3 TDD implementation proceed with zero unresolved decisions.
- **Target Users**: Benchmark operators, AI/SWE platform engineers, and engineering leaders comparing coding-agent CLIs, foundation models, and harness configurations across real Git repositories.
- **In Scope**:
  1. **Contamination-Free Isolated Sandbox (`sandbox.py`)**: Replace attached `git worktree add` with a read-only `git read-tree` + `git checkout-index` snapshot unpacked into a fresh single-commit `git init` repository truncated strictly at `base_commit`, plus POSIX process-group timeout termination (`start_new_session=True` + `os.killpg` SIGTERM -> SIGKILL) in both verification and agent execution.
  2. **Matrix Config Identity, Safe Argv Substitution & Native CLI Parity (`models.py`, `adapters.py`, `cli.py`, `examples/`)**: Add optional `id`, `label`, `canonical_model`, `argv`, `timeout_seconds`, and `pricing` to `MatrixEntry`; fix `CommandTemplateAdapter` to split the template before single-pass per-token `{model}`/`{prompt}` substitution (and accept explicit `argv`); update `ClaudeCodeAdapter` to pass `--model <model> --output-format json` (retaining `ANTHROPIC_MODEL`/`CLAUDE_MODEL`); add native `CodexAdapter` (`codex exec --json --model <model> --sandbox workspace-write -- <prompt>`); and enforce strict matrix, pricing, and CLI flag validation.
  3. **Prompt-Cache Token Normalization, Telemetry Provenance & Configurable Pricing (`models.py`, `telemetry.py`, `cli.py`)**: Harvest and normalize disjoint (`agy`, `claude`) and subset (`codex`, OpenAI `prompt_tokens_details.cached_tokens`, Gemini `cached_content_token_count`) prompt-cache fields into `uncached_input_tokens`, `cache_read_tokens`, `cache_creation_tokens`, total `prompt_tokens`, and `cache_hit_rate`; tag every run with `telemetry_source` (`native`, `transcript`, `regex`, `estimated`, `missing`, `unknown`) and `cost_source`; guard against stdout+transcript double-counting; add cache-aware model pricing and `--pricing <json>` overrides.
  4. **Polyglot Test Parsing & Exact `FAIL_TO_PASS` / `PASS_TO_PASS` Regressions (`telemetry.py`, `runner.py`, `models.py`)**: Add granular per-test node parsing across `pytest`, `unittest`, `vitest`, `jest`, `go test` (`-json` and `-v`), `cargo test`, and JUnit XML; execute a cached once-per-task `base_commit` baseline test pass to compute exact `regression_delta`, `fail_to_pass_*`, and `pass_to_pass_*`; classify every run with a deterministic 7-value `failure_reason` enum.
  5. **Content-Hashed Cache, Per-Run Forensic Artifacts, `--repeats k` & `--concurrency N` (`runner.py`, `adapters.py`, `cli.py`)**: Key resume cache by `(task_id, config_id, trial_index, content_hash)` while never treating `cli_missing` runs as completed cache hits; persist `runs/<safe_run_id>/{agent.patch,verify.log,stdout.log,stderr.log}` with strict path containment; support `--repeats k` (default `1`) and `--concurrency N` (default `1`) with thread-safe `ThreadPoolExecutor` scheduling, per-task baseline locking, atomic `results.jsonl` updates, multi-active `LIVE_STATUS.md`, and concurrency-safe Antigravity transcript attribution.
  6. **Fair Cohort Scoring, Multi-Trial Statistics, Stratified Breakdown & Pareto Frontier (`report.py`)**: Group summaries by `config_id`; pair Axis 2 by `canonical_model`; compute cohort Speed/Precision/Token/Churn bounds strictly over resolved runs (and Token/CPRT winners strictly over measured-telemetry runs); replace under-edit-biased churn scoring with symmetric `1.0x` proximity `100 / (1 + abs(log(churn)))`; report `Pass@1` with 95% Wilson CI, `pass@k`, and `pass^k`; stratify results by `category`, `difficulty`, and `language`; and render an inline SVG Accuracy-vs-CPRT Pareto chart in `report.html` plus Pareto flags in `report.md`.
- **Out of Scope**:
  - P2 operational controls: `--preflight`, `--only <config_id>`, `--tasks <glob>`, `--retry-failed`, `--max-cost-usd`, and `--sandbox docker`.
  - Native `gemini-cli` adapter (users invoke Gemini CLI via `argv` or `command_template`).
  - LLM-as-a-judge trajectory auditing.
  - Changes to `mine-tasks` (`miner.py` mining pipeline) or adding external PyPI runtime dependencies. Exception: Amendment A1 (§8, A1-9..A1-10) and Amendment A2 (§9, A2-5) make narrow prompt-quality, Go `-v`, and merge-dedup fixes in `miner.py`.

---

## 2. User Stories & Acceptance Criteria (Gherkin Scenarios)

### Story 1: Contamination-Free Sandbox & Process-Group Timeout Cleanup
**As a** benchmark operator  
**I want** every agent run to execute in an isolated Git snapshot containing zero post-`base_commit` history and to terminate child processes cleanly on timeout  
**So that** agents cannot cheat via `git log --all` and timed-out runs leave zero orphaned subprocesses or host repository mutations.

#### Scenario 1.1: Future commits, branches, tags, and reflogs are unreachable inside the sandbox
```gherkin
Given a target Git repository with commit C1 ("base"), future commit C2 ("ground-truth fix + hidden test"), branch "main" at C2, and tag "v2.0" at C2
When WorktreeSandbox(repo_path, C1) enters
Then "git rev-list --all --count" inside worktree_path equals 1
And "git show <C2>" inside worktree_path exits non-zero ("bad object")
And "git tag -l" and "git remote -v" inside worktree_path return empty output
And tracked files marked "export-ignore" in ".gitattributes" at C1 are still present in worktree_path
And the target repository's active branch, working tree, index, and ".git/worktrees" remain untouched
```

#### Scenario 1.2: Invalid or option-like `base_commit` fails closed before creating workspace files
```gherkin
Given a target Git repository and an invalid base_commit "--exec=id" or "deadbeefdeadbeef"
When WorktreeSandbox(repo_path, base_commit) enters
Then sandbox creation raises ValueError or CalledProcessError before initializing a workspace
And any created temporary parent directory is cleaned up without touching the source repository
```

#### Scenario 1.3: Process group is terminated on agent or verification command timeout
```gherkin
Given an agent command or verification test command that spawns a long-running grandchild process and exceeds timeout_seconds
When BaseToolAdapter.execute() or run_command_in_worktree() hits timeout_seconds
Then the harness sends SIGTERM to the entire child process group followed by SIGKILL after a 1.0s grace period if still alive
And the return payload marks timed_out=True and neither the direct child nor the grandchild process remains alive
```

### Story 2: Safe Custom CLI Argv, Native Telemetry Parity & Canonical Axis 2 Alignment
**As a** benchmark engineer  
**I want** custom command templates and explicit `argv` lists to keep prompts intact, and built-in adapters (`antigravity`, `claude-code`, `codex`) to emit structured JSON usage and align equivalent models in Axis 2  
**So that** cross-tool comparisons are crash-free, fairly paired, and free of heuristic token bias.

#### Scenario 2.1: Multi-word and quoted prompts remain a single argv element
```gherkin
Given a MatrixEntry with command_template "codex exec --model {model} {prompt}" and prompt "Fix don't-crash bug\nHandle `quotes` safely"
When CommandTemplateAdapter.build_command_and_env() constructs the argv list
Then the resulting argv is ["codex", "exec", "--model", "<model>", "Fix don't-crash bug\nHandle `quotes` safely"]
And no shlex ValueError is raised on unmatched apostrophes or backticks
```

#### Scenario 2.2: Explicit `argv` array and strict matrix validation reject malformed or conflicting configs
```gherkin
Given a matrix.json entry with:
  - Case A: explicit "argv": ["my-cli", "--model", "{model}", "--prompt", "{prompt}"]
  - Case B: both "command_template" and "argv" specified
  - Case C: duplicate effective config_id across two entries without distinct "id" fields
  - Case D: unsafe "id": "../escape" or "timeout_seconds": 0 or "pricing": {"input": -1}
When "swe-ai-bench run --matrix <file>" validates the matrix
Then Case A succeeds and builds argv without shell tokenization
And Cases B, C, and D fail fast with exit code 2 and a clear error on stderr before mining or creating output files
```

#### Scenario 2.3: Native Claude Code and Codex adapters emit structured JSON flags
```gherkin
Given MatrixEntry(tool="claude-code", model="claude-opus-5-5") and MatrixEntry(tool="codex", model="gpt-5.2")
When create_adapter() builds their commands
Then ClaudeCodeAdapter produces ["claude", "-p", prompt, "--model", "claude-opus-5-5", "--output-format", "json", "--dangerously-skip-permissions"]
And CodexAdapter produces ["codex", "exec", "--json", "--model", "gpt-5.2", "--sandbox", "workspace-write", "--", prompt]
```

#### Scenario 2.4: Canonical model normalization pairs equivalent models across tools in Axis 2
```gherkin
Given runs for antigravity/"opus-5.5-high" and claude-code/"claude-opus-5-5" without explicit canonical_model overrides
When reports are generated
Then both runs resolve canonical_model="claude-opus-5-5"
And both appear side-by-side under "Foundation Model: claude-opus-5-5" in Axis 2
```

### Story 3: Prompt-Cache Token Normalization, Telemetry Provenance & Cache-Aware Pricing
**As a** platform lead evaluating real LLM spend  
**I want** prompt-cache read and write tokens normalized accurately across Antigravity, Claude Code, and Codex with configurable pricing and explicit telemetry provenance  
**So that** context volume, cache hit rate, estimated cost, and CPRT reflect reality and heuristic estimates never win efficiency badges.

#### Scenario 3.1: Disjoint (`agy`, `claude`) vs. subset (`codex`) cache accounting normalize uniformly
```gherkin
Given:
  - Antigravity transcript steps with input_tokens=10000, cache_read_tokens=90000, output_tokens=500
  - Claude Code JSON with usage.input_tokens=5000, cache_creation_input_tokens=15000, cache_read_input_tokens=80000, output_tokens=600, total_cost_usd=0.095
  - Codex JSONL turn.completed events with usage.input_tokens=100000, cached_input_tokens=85000, output_tokens=700
When parse_agent_telemetry() processes each payload
Then Antigravity yields uncached_input_tokens=10000, cache_read_tokens=90000, cache_creation_tokens=0, prompt_tokens=100000, cache_hit_rate=0.9, telemetry_source="transcript"
And Claude Code yields uncached_input_tokens=5000, cache_read_tokens=80000, cache_creation_tokens=15000, prompt_tokens=100000, cache_hit_rate=0.8, estimated_cost_usd=0.095, cost_source="provider", telemetry_source="native"
And Codex yields uncached_input_tokens=15000, cache_read_tokens=85000, cache_creation_tokens=0, prompt_tokens=100000, cache_hit_rate=0.85, telemetry_source="native"
```

#### Scenario 3.2: No double-counting when both stdout JSON and linked Antigravity transcript exist
```gherkin
Given an Antigravity stdout JSON with usage.input_tokens=10000, usage.output_tokens=500, conversation_id="conv-1" (no cache_read_tokens in stdout)
And a linked transcript for "conv-1" with PLANNER_RESPONSE steps summing input_tokens=10000, cache_read_tokens=40000, output_tokens=500
When parse_agent_telemetry() executes
Then prompt_tokens equals 50000 (10000 uncached + 40000 cache_read, NOT 60000) and completion_tokens equals 500
```

#### Scenario 3.3: External `--pricing` file and per-entry `pricing` override built-in rates and fail fast on invalid schemas
```gherkin
Given a pricing JSON file defining {"gpt-5.2": {"input": 2.0, "output": 10.0, "cache_read": 0.2, "cache_write": 2.5}}
When "swe-ai-bench run --pricing pricing.json ..." executes for a Codex run with 20k uncached, 80k cache_read, 10k output
Then estimated_cost_usd equals 0.156 and cost_source equals "custom_pricing"
And if --pricing points to a missing, malformed, or negative-rate JSON file, CLI exits with code 2 before running any task
```

#### Scenario 3.4: Estimated and missing-telemetry runs cannot win Token Efficiency or Lowest CPRT
```gherkin
Given Config A (Pass@1=100%, telemetry_source="native", prompt_tokens=50000, cost=$0.12) and Config B (Pass@1=100%, telemetry_source="estimated", prompt_tokens=250, cost=$0.0014)
When report summaries and badges are computed
Then Config B is excluded from cohort min_tok and Lowest CPRT calculations
And Config A receives 100% Token Efficiency and the Lowest CPRT badge while Config B shows "N/A (est.)" for Token Efficiency
```

### Story 4: Polyglot Test Parsing, Exact Baseline Regressions & Failure Forensics
**As a** benchmark operator running multi-language suites  
**I want** exact per-test `FAIL_TO_PASS` and `PASS_TO_PASS` parsing across mainstream stacks plus persisted per-run diffs, logs, and structured failure reasons  
**So that** regressions reflect real broken existing tests and every failed run is debuggable after completion.

#### Scenario 4.1: Polyglot test outputs parse granular test counts and node IDs
```gherkin
Given sample outputs from pytest -v, unittest -v, vitest, jest, go test -json, go test -v, cargo test, and JUnit XML
When parse_test_runner_details() parses each output
Then each returns exact tests_passed, tests_failed, framework name, and canonical passed_tests / failed_tests node IDs
And malformed JUnit XML falls back cleanly without raising an unhandled exception
```

#### Scenario 4.2: Cached per-task baseline computes exact `FAIL_TO_PASS` and `PASS_TO_PASS` regressions
```gherkin
Given a task where unmodified base_commit + test_patch.diff has 3 passing baseline tests (P2P) and 5 failing new tests (F2P)
And Matrix has 3 configurations executed against this task
When the runner executes the task
Then the baseline test pass executes exactly once for the task and is reused by all 3 configurations
And a configuration that fails all 5 F2P tests while keeping all 3 P2P tests passing records regression_delta=0, fail_to_pass_passed=0, fail_to_pass_total=5, pass_to_pass_passed=3, pass_to_pass_total=3
And a configuration that passes all 5 F2P tests while breaking 1 P2P test records pass_at_1=False, regression_delta=1, pass_to_pass_passed=2, pass_to_pass_total=3
```

#### Scenario 4.3: Per-run forensic artifacts and structured `failure_reason` are persisted safely
```gherkin
Given a matrix run producing a passing run, a missing-CLI run (exit 127), a timed-out run with no edits, and a patch-apply failure
When the runs complete
Then each run writes "runs/<safe_run_id>/{agent.patch,verify.log,stdout.log,stderr.log}" strictly inside output_dir/runs/
And meta.artifact_dir stores the relative path "runs/<safe_run_id>"
And failure_reason is classified respectively as "passed", "cli_missing", "timeout", and "patch_apply_failed"
And re-running the matrix automatically re-executes the "cli_missing" entry while reusing cached completed entries with matching content_hash
```

### Story 5: Multi-Trial Reliability (`--repeats k`), Parallel Execution (`--concurrency N`) & Fair Pareto Reports
**As an** engineering leader  
**I want** repeatable trials (`--repeats k`), bounded parallel execution (`--concurrency N`), resolved-only fair scoring, stratified category/difficulty/language tables, and an Accuracy-vs-CPRT Pareto chart  
**So that** multi-trial sweeps complete quickly, variance is quantified, and executive reports highlight true Pareto-optimal configurations.

#### Scenario 5.1: Content-hashed resume cache supports A/B configs and invalidates on task or timeout edits
```gherkin
Given two matrix entries with the same (tool="antigravity", model="opus-5.5-high") differentiated by id="agy-default" and id="agy-custom" (different env)
When the matrix executes once, then prompt.md or --timeout changes and the matrix re-runs
Then both A/B configs execute independently without cache collisions on the first run
And changing prompt.md, test_patch.diff, test_cmd, or timeout changes content_hash and re-executes invalidated jobs on the second run
```

#### Scenario 5.2: Parallel execution (`--concurrency N`) maintains data integrity and transcript isolation
```gherkin
Given 2 tasks x 2 configs x 2 repeats (8 runs) executed with "--concurrency 4 --repeats 2"
When BenchmarkOrchestrator.run_all() runs
Then up to 4 isolated sandboxes execute concurrently without corrupting results.jsonl, report.md, report.html, LIVE_STATUS.md, or per-run artifact files
And concurrent Antigravity runs never misattribute another worker's transcript on timeout
And final results.jsonl contains exactly 8 deterministic records ordered by (task, config, trial_index)
```

#### Scenario 5.3: Fair scoring, multi-trial statistics, stratified tables, and SVG Pareto frontier render cleanly
```gherkin
Given multi-trial records across 3 configs (including 1 failed 0%-pass fast config with 0.05x churn, 1 passing config with 1.0x churn, and 1 passing config with 0.3x churn) across tasks with differing categories, difficulties, and languages
When generate_reports() runs
Then the 0%-pass config scores 0.0 (N/A sub-scores) and does not distort cohort speed/token/precision minimums for passing configs
And the 1.0x churn passing config receives 100.0% churn_score while the 0.3x churn config receives 45.4% churn_score
And report.md and report.html display Pass@1 with 95% Wilson CI, pass@k, pass^k, Cache Hit %, Failure Reason, stratified Category/Difficulty/Language breakdowns, and Pareto-optimal indicators plus an inline SVG Accuracy-vs-CPRT Pareto chart in report.html
```

---

## 3. Architecture & Interface Contracts

### 3.1 System Architecture Diagram (Mermaid)

```mermaid
flowchart LR
    CLI["CLI Parser & Schema Validator<br/>(cli.py: run / report / monitor)"] -->|"Validated MatrixEntry[],<br/>PricingCatalog, repeats, concurrency"| Orch["BenchmarkOrchestrator<br/>(runner.py)"]

    subgraph ConcurrencyLayer["Bounded Parallel Execution (ThreadPoolExecutor + Locks)"]
        Orch -->|"Per-task once lock"| BaseSB["Isolated Baseline Sandbox<br/>(sandbox.py: read-tree + git init)"]
        Orch -->|"1..N workers"| Worker["Run Worker<br/>(task, config_id, trial)"]
    end

    subgraph TrustBoundary["Contamination-Free Sandbox Boundary"]
        BaseSB -.->|"Read-only tree at base_commit"| Repo[("Target Git Repo<br/>(Never Mutated)")]
        Worker -->|"Private tmp index"| RunSB["Isolated Run Sandbox<br/>(Single-commit HEAD, 0 future refs)"]
        RunSB -.->|"Read-only tree at base_commit"| Repo
        Worker -->|"Process group (start_new_session)"| Adapter["CLI Adapters<br/>(Antigravity / ClaudeCode / Codex / Template)"]
        Adapter -->|"stdout / stderr / transcript"| Telemetry["Telemetry & Polyglot Parser<br/>(telemetry.py)"]
    end

    Worker -->|"Atomic lock (_io_lock)"| Artifacts[("output_dir/runs/<run_id>/<br/>agent.patch, verify.log, stdout/stderr")]
    Worker -->|"Atomic lock (_io_lock)"| JSONL[("output_dir/results.jsonl<br/>+ LIVE_STATUS.md + live.log")]
    JSONL --> Report["Report Generator<br/>(report.py: Fair Scoring, CI, Stratified, SVG Pareto)"]
    Report --> Out[("report.md + report.html")]
```

### 3.2 Sequence Diagram for Complex Flows (Mermaid)

```mermaid
sequenceDiagram
    autonumber
    actor Operator
    participant CLI as "cli.py"
    participant Orch as "BenchmarkOrchestrator"
    participant BaseLock as "Per-Task Baseline Cache"
    participant Sandbox as "Isolated WorktreeSandbox"
    participant Adapter as "Tool Adapter (PGID)"
    participant Tel as "Telemetry & Polyglot Parser"
    participant IO as "Atomic Output Store (_io_lock)"

    Operator->>CLI: swe-ai-bench run --matrix m.json --pricing p.json --repeats k --concurrency N
    CLI->>CLI: Strict validate matrix, pricing, repeats>=1, concurrency>=1
    alt Validation fails
        CLI-->>Operator: stderr "Error: ..." (exit 2)
    else Validated
        CLI->>Orch: run_all()
        Orch->>IO: Load existing results.jsonl, index completed (task, config_id, trial, content_hash) excluding cli_missing
        par Up to N concurrent workers for pending jobs
            Orch->>Sandbox: Enter isolated base_commit snapshot (read-only on source repo)
            Orch->>Adapter: execute(start_new_session=True, timeout=effective_timeout)
            alt Agent times out
                Adapter->>Adapter: Capture pgid -> SIGTERM -> catch TimeoutExpired(1.0s) -> SIGKILL
            end
            Adapter-->>Orch: stdout, stderr, exit_code, timed_out, attributed transcript_path
            alt tool_exit_code == 127 (cli_missing)
                Orch->>Orch: Short-circuit verification/baseline (failure_reason="cli_missing", telemetry_source="missing")
            else Agent executed
                Orch->>Sandbox: capture_diff_stats() vs base snapshot SHA -> raw_diff, lines_added/deleted, edited_files
                Orch->>Sandbox: apply_patch(test_patch)
                alt patch_ok is False
                    Orch->>Orch: failure_reason="patch_apply_failed", pass_at_1=False (skip baseline & test_cmd)
                else patch_ok is True
                    Orch->>BaseLock: get_or_compute_baseline(task) [lazy, once per task]
                    alt First worker for task
                        BaseLock->>Sandbox: Enter isolated base_commit snapshot + apply test_patch + run test_cmd
                        Sandbox->>Tel: parse_test_runner_details() -> P2P & F2P baseline
                        BaseLock-->>Orch: Cached BaselineResult
                    else Baseline already cached
                        BaseLock-->>Orch: Reuse cached BaselineResult
                    end
                    Orch->>Sandbox: run_command(test_cmd) [PGID-guarded]
                    Sandbox->>Tel: parse_test_runner_details() + diff against BaselineResult -> regression_delta, F2P, P2P
                end
                Orch->>Tel: parse_agent_telemetry() -> normalized cache/input/output tokens, telemetry_source, cost_source
            end
            Orch->>IO: Persist runs/<safe_run_id>/{agent.patch,verify.log,stdout.log,stderr.log}
            Orch->>IO: Acquire _io_lock -> supersede (task, config_id, trial), atomic results.jsonl, LIVE_STATUS.md, reports
        end
        Orch-->>Operator: Final sorted results.jsonl, report.md, report.html (exit 0)
    end
```

### 3.3 Data Models & Schemas

#### A. Matrix Entry JSON Schema (`--matrix`)
```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "title": "MatrixConfig",
  "type": "array",
  "minItems": 1,
  "items": {
    "type": "object",
    "properties": {
      "id": { "type": "string", "pattern": "^[A-Za-z0-9._:-]{1,128}$", "not": { "enum": [".", ".."] } },
      "label": { "type": "string", "minLength": 1, "maxLength": 160 },
      "canonical_model": { "type": "string", "minLength": 1, "maxLength": 128 },
      "tool": { "type": "string", "minLength": 1, "maxLength": 64 },
      "model": { "type": "string", "minLength": 1, "maxLength": 128 },
      "command_template": { "type": ["string", "null"], "minLength": 1 },
      "argv": {
        "type": ["array", "null"],
        "minItems": 1,
        "items": { "type": "string", "minLength": 1 }
      },
      "env": {
        "type": "object",
        "additionalProperties": { "type": "string" }
      },
      "timeout_seconds": { "type": ["integer", "null"], "minimum": 1, "maximum": 86400 },
      "pricing": {
        "type": ["object", "null"],
        "properties": {
          "input": { "type": "number", "minimum": 0 },
          "output": { "type": "number", "minimum": 0 },
          "cache_read": { "type": "number", "minimum": 0 },
          "cache_write": { "type": "number", "minimum": 0 }
        },
        "required": ["input", "output"],
        "additionalProperties": false
      }
    },
    "required": ["tool", "model"],
    "additionalProperties": false
  }
}
```
Additional semantic validation rules (enforced in `_load_matrix_file()` and `BenchmarkOrchestrator.__init__()`):
- `_load_matrix_file()` enforces `minItems: 1`; `BenchmarkOrchestrator.__init__()` continues to accept `matrix=[]` (empty list) for unit/helper tests while enforcing duplicate `config_id` rejection whenever `matrix` is non-empty.
- `id` (if non-null) must match `^[A-Za-z0-9._:-]{1,128}$`, must NOT be `"."` or `".."`, and must NOT contain `".."` path segments.
- `argv` (if non-null) must be a non-empty list of strings where `argv[0].strip() != ""` (rejecting whitespace-only executables).
- `command_template` and `argv` are mutually exclusive (error if both are non-null).
- Effective `config_id = entry.id or f"{entry.tool}:{entry.model}"` must be unique across all entries in the matrix.
- Every numeric value in `pricing` must reject Python `bool`, `NaN`, `Infinity`, and negatives (`< 0.0`).
- `timeout_seconds` must reject Python `bool` and integers `< 1` or `> 86400`.
- If `command_template` is provided, validate `shlex.split(command_template)` succeeds and produces at least 1 token with non-empty `tokens[0].strip()`.

#### B. External Pricing JSON Schema (`--pricing`)
```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "title": "PricingCatalogOverride",
  "type": "object",
  "minProperties": 1,
  "additionalProperties": {
    "type": "object",
    "properties": {
      "input": { "type": "number", "minimum": 0 },
      "output": { "type": "number", "minimum": 0 },
      "cache_read": { "type": "number", "minimum": 0 },
      "cache_write": { "type": "number", "minimum": 0 }
    },
    "required": ["input", "output"],
    "additionalProperties": false
  }
}
```
When `cache_read` or `cache_write` is omitted in an override entry, default `cache_read = round(0.10 * input, 6)` and `cache_write = round(1.25 * input, 6)` for Anthropic keys (`claude*`, `opus*`, `sonnet*`, `haiku*`) or `1.00 * input` for Gemini/OpenAI/other keys (with `gpt-4.1` defaulting `cache_read = 0.25 * input`).

#### C. Extended Dataclasses (`src/swe_ai_bench/models.py`)
All new fields carry backward-compatible defaults so legacy `results.jsonl` records and legacy test constructors work without breaking:
- `MatrixEntry`:
  - Existing: `tool: str`, `model: str`, `command_template: str | None = None`, `env: dict[str, str] = field(default_factory=dict)`
  - Added: `id: str | None = None`, `label: str | None = None`, `canonical_model: str | None = None`, `argv: tuple[str, ...] | None = None`, `timeout_seconds: int | None = None`, `pricing: dict[str, float] | None = None`
  - Properties:
    - `config_id -> str`: `self.id if self.id else f"{self.tool}:{self.model}"`
    - `display_label -> str`: `self.label if self.label else (self.id if self.id else f"{self.tool} / {self.model}")`
    - `effective_canonical_model -> str`: `self.canonical_model if self.canonical_model else normalize_canonical_model(self.model)`
- `RunMeta`:
  - Existing: `repo_path`, `base_commit`, `task`, `tool`, `model`
  - Added: `config_id: str = ""`, `label: str = ""`, `canonical_model: str = ""`, `trial_index: int = 1`, `content_hash: str = ""`, `artifact_dir: str = ""`
  - `RunMeta.__post_init__()` automatically backfills missing derived fields on BOTH direct Python construction and JSON deserialization:
    - If `self.config_id == ""`: `self.config_id = f"{self.tool}:{self.model}"`
    - If `self.label == ""`: `self.label = f"{self.tool} / {self.model}"`
    - If `self.canonical_model == ""`: `self.canonical_model = normalize_canonical_model(self.model)`
- `CorrectnessMetrics`:
  - Existing: `pass_at_1`, `tests_passed`, `tests_failed`, `regression_delta`, `verification_exit_code`
  - Added: `failure_reason: str = "passed"`, `fail_to_pass_passed: int = 0`, `fail_to_pass_total: int = 0`, `pass_to_pass_passed: int = 0`, `pass_to_pass_total: int = 0`, `test_framework: str = "generic"`
- `EconomicsMetrics`:
  - Existing: `prompt_tokens` (total prompt input volume), `completion_tokens`, `token_in_out_ratio`, `wall_clock_seconds`, `timed_out`, `estimated_cost_usd`
  - Added: `uncached_input_tokens: int = 0`, `cache_read_tokens: int = 0`, `cache_creation_tokens: int = 0`, `cache_hit_rate: float = 0.0`, `telemetry_source: str = "unknown"`, `cost_source: str = "estimated"`
- `BenchmarkRunRecord.from_dict(data)` backward-compatibility backfills:
  - Filter each nested sub-dict strictly to known dataclass field names so future additive JSON keys never raise `TypeError`.
  - `RunMeta.__post_init__()` backfills `config_id`, `label`, and `canonical_model` whenever absent or empty.
  - If `"failure_reason"` is absent in `correctness`: backfill `"passed"` if `pass_at_1` else (`"timeout"` if `economics.timed_out` else `"test_failed"`).
  - If `"uncached_input_tokens"` is absent in `economics`: backfill `max(0, prompt_tokens - cache_read_tokens - cache_creation_tokens)`.
  - If `"cache_hit_rate"` is absent in `economics`: backfill `round(cache_read_tokens / float(prompt_tokens), 4) if prompt_tokens > 0 else 0.0`.

#### D. Exact Deterministic Algorithms & Formulas (Zero-Decision Contracts)

1. **`normalize_canonical_model(model: str) -> str`** (`models.py`):
   - Lowercase and strip whitespace.
   - Strip a single trailing effort tier suffix if present: `-xhigh`, `-high`, `-medium`, `-low`, `-max`, `-none`.
   - Apply Claude alias normalization via `re.match(r"^(?:claude-)?(opus|sonnet|haiku)-(\d+)[.-](\d+)$", norm)` -> `f"claude-{family}-{major}-{minor}"` (for example: `opus-5.5-high` -> `claude-opus-5-5`, `claude-opus-5.5` -> `claude-opus-5-5`, `sonnet-4.6` -> `claude-sonnet-4-6`).
   - Return stripped normalized string for all other models (for example: `gemini-4-neon-high` -> `gemini-4-neon`, `gpt-5.2-high` -> `gpt-5.2`).

2. **Isolated Sandbox Creation, Diffing & Patch Diagnostics (`sandbox.py`)**:
   - Validate `base_commit`: reject empty string, whitespace, `"\x00"`, or leading `-`; run `git rev-parse --verify --end-of-options <base_commit>^{commit}` in `self.repo_path` with `_clean_git_env()`; obtain `resolved_sha` and `resolved_git_dir` (`git rev-parse --absolute-git-dir`).
   - Create `self._parent_tmp = Path(tempfile.mkdtemp(prefix=self.prefix))` and `self.worktree_path = self._parent_tmp / "workspace"` (`mkdir`).
   - On any exception inside `__enter__`, clean up `self._parent_tmp` immediately before re-raising.
   - Populate `self.worktree_path` without touching `self.repo_path` (works on regular, worktree, and bare repos across POSIX and Windows):
     - `tmp_index = self._parent_tmp / "export.index"`
     - `export_env = _clean_git_env() | {"GIT_DIR": resolved_git_dir, "GIT_WORK_TREE": str(self.worktree_path), "GIT_INDEX_FILE": str(tmp_index)}`
     - Run `git -c core.autocrlf=false read-tree <resolved_sha>` with `cwd=self.worktree_path, env=export_env`.
     - Run `git -c core.autocrlf=false checkout-index -a -f` with `cwd=self.worktree_path, env=export_env`.
     - Remove `tmp_index` (`unlink(missing_ok=True)`).
   - Initialize standalone single-commit Git repository inside `self.worktree_path` using `_clean_git_env()`:
     - `git init -b main`
     - `git config user.email benchmark@swe-ai-bench.local`
     - `git config user.name "SWE AI Bench"`
     - `git config commit.gpgsign false`
     - `git config core.autocrlf false`
     - `git add -f -A`
     - `git commit --allow-empty --no-verify -m "Base snapshot (<resolved_sha[:12]>)"`
     - Capture `self._snapshot_head_sha = git rev-parse HEAD`.
   - Call `self._ensure_venv_symlink()` AFTER the initial commit.
   - `capture_diff_stats()`: run `git add -N .` and diff against `self._snapshot_head_sha` (`git diff --numstat <snapshot_head_sha>` and `git diff <snapshot_head_sha>`) so agent edits are measured accurately even if the agent ran `git add` or `git commit` inside the sandbox.
   - `apply_patch()`: record `self.last_patch_error: str = ""` (populating `git apply` stderr or path-containment rejection message when returning `False`) so `verify.log` captures actionable patch-apply diagnostics.
   - `__exit__`: guard `_restore_parent_venv_editable_pths()` with a module-level `_VENV_PTH_LOCK = threading.Lock()`, unlink `self.worktree_path / ".venv"` if symlink, and remove `self._parent_tmp` via `shutil.rmtree(self._parent_tmp, ignore_errors=True)` (zero calls to `git worktree remove`/`prune` on `self.repo_path`).

3. **Process-Group Timeout Termination (`sandbox.py`, `adapters.py`)**:
   - Spawn agent and verification subprocesses with `start_new_session=True` on POSIX (`os.name == "posix"`). Rewrite `run_command_in_worktree()` from `subprocess.run()` to `subprocess.Popen()` + `communicate(timeout=timeout_seconds)` with bounded post-kill drain (`communicate(timeout=2.0)`).
   - Shared helper `_terminate_process_group(proc: subprocess.Popen[str]) -> None`:
     - If `proc.poll() is not None`: return immediately (never signal an already-reaped PID).
     - On POSIX (`os.name == "posix"` and `hasattr(os, "killpg")`): capture `pgid = os.getpgid(proc.pid)` (guarding `ProcessLookupError`); send `os.killpg(pgid, signal.SIGTERM)` (ignoring `ProcessLookupError`/`PermissionError`); wait `try: proc.wait(timeout=1.0)` — ONLY inside `except subprocess.TimeoutExpired:` send `os.killpg(pgid, signal.SIGKILL)` and `proc.wait(timeout=2.0)`.
     - On non-POSIX: `proc.terminate()`, `try: proc.wait(timeout=1.0)`, `except subprocess.TimeoutExpired: proc.kill(); proc.wait(timeout=2.0)`.

4. **CLI Adapters, Prompt-Cache Normalization & Configurable Pricing (`adapters.py`, `telemetry.py`)**:
   - **Adapters (`adapters.py`)**:
     - `CommandTemplateAdapter(command_template: str | None = None, argv: tuple[str, ...] | list[str] | None = None)`: when `argv` is given, use `list(argv)` directly; when `command_template` is given, split once with `shlex.split(command_template)`. Perform single-pass placeholder substitution per token using `re.sub(r"\{model\}|\{prompt\}", lambda m: model if m.group(0) == "{model}" else prompt, tok)` so `{model}` containing `"{prompt}"` never double-expands.
     - `ClaudeCodeAdapter`: `["claude", "-p", prompt, "--model", model, "--output-format", "json", "--dangerously-skip-permissions"]`, retaining `env["ANTHROPIC_MODEL"] = model` and `env["CLAUDE_MODEL"] = model`.
     - `CodexAdapter` (`tool` in `("codex", "codex-cli")`): `["codex", "exec", "--json", "--model", model, "--sandbox", "workspace-write", "--", prompt]` (`--` guards leading-dash prompts from option parsing).
     - `create_adapter(entry)` precedence: `entry.argv` -> `CommandTemplateAdapter(argv=entry.argv)`; `entry.command_template` -> `CommandTemplateAdapter(command_template=entry.command_template)`; `antigravity`/`agy` -> `AntigravityAdapter()`; `claude-code`/`claude` -> `ClaudeCodeAdapter()`; `codex`/`codex-cli` -> `CodexAdapter()`; else raise `ValueError`.
   - **Prompt-Cache Disjoint vs. Subset Normalization (`telemetry.py`)**:
     - For each parsed JSON object (stdout JSON/JSONL or transcript JSONL), extract non-negative `int`s (rejecting `bool`):
       - `raw_in = int(src.get("input_tokens") or src.get("prompt_tokens") or 0)`
       - `raw_out = int(src.get("output_tokens") or src.get("completion_tokens") or 0) + int(src.get("thinking_tokens") or 0)`
       - Disjoint keys: `disjoint_read = int(src.get("cache_read_tokens") or src.get("cache_read_input_tokens") or 0)`, `disjoint_create = int(src.get("cache_creation_tokens") or src.get("cache_creation_input_tokens") or 0)`.
       - Subset keys: `details_cached` from `src["prompt_tokens_details"]["cached_tokens"]` or `src["input_tokens_details"]["cached_tokens"]` (if dict); `subset_read = int(src.get("cached_input_tokens") or src.get("cached_content_token_count") or details_cached or 0)`.
       - `obj_has_usage = (raw_in + raw_out + disjoint_read + disjoint_create + subset_read) > 0` (empty `"usage": {}` does NOT count as usage).
       - If `disjoint_read > 0 or disjoint_create > 0`: `uncached = raw_in`, `cache_read = disjoint_read`, `cache_create = disjoint_create`.
       - Else if `subset_read > 0`: `cache_read = min(raw_in, subset_read) if raw_in > 0 else subset_read`, `uncached = max(0, raw_in - cache_read)`, `cache_create = 0`.
       - Else: `uncached = raw_in`, `cache_read = 0`, `cache_create = 0`.
     - Provider cost extraction: track last valid finite non-negative float from top-level `"total_cost_usd"` (Claude Code final JSON summary) if present; otherwise sum valid finite non-negative floats from per-event `"cost_usd"` (or `None` if none present).
     - Double-count guard between stdout JSON and linked transcript:
       - Track stdout totals (`s_has_usage`, `s_uncached`, `s_cache_read`, `s_cache_create`, `s_out`) and transcript totals (`t_has_usage`, `t_uncached`, `t_cache_read`, `t_cache_create`, `t_out`) independently.
       - If `tool_exit_code == 127`: zero tokens/cost, `telemetry_source = "missing"`, `cost_source = "missing"`.
       - Else if `s_has_usage` and `s_cache_read > 0`: use stdout (`telemetry_source = "native"`).
       - Else if `s_has_usage` and `s_cache_read == 0` and `t_has_usage` and `t_cache_read > 0`: use `(t_uncached, t_cache_read, t_cache_create, max(t_out, s_out))` with `telemetry_source = "transcript"` (preserves stdout `thinking_tokens` without double-counting input/cache).
       - Else if `s_has_usage`: use stdout (`telemetry_source = "native"`).
       - Else if `t_has_usage`: use transcript (`telemetry_source = "transcript"`).
       - Else if regex match on combined logs: use regex (`telemetry_source = "regex"`, `cache_read = 0`, `cache_create = 0`).
       - Else: heuristic fallback `max(250, ...)` / `max(80, ...)`, `telemetry_source = "estimated"`, `cost_source = "estimated"`.
     - `prompt_tokens = uncached_input_tokens + cache_read_tokens + cache_creation_tokens`.
     - `cache_hit_rate = round(cache_read_tokens / float(prompt_tokens), 4) if prompt_tokens > 0 else 0.0`.
   - **Pricing Lookup & `cost_source` (`telemetry.py`)**:
     - Keep `MODEL_PRICING_PER_1M` keys and `(input, output)` 2-tuple values unchanged.
     - Built-in cache multipliers applied to `(in_rate, out_rate)` when not explicitly overridden:
       - Anthropic (`claude*`, `opus*`, `sonnet*`, `haiku*`): `cache_read = 0.10 * in_rate`, `cache_write = 1.25 * in_rate`.
       - Gemini (`gemini*`): `cache_read = 0.10 * in_rate`, `cache_write = 1.00 * in_rate`.
       - OpenAI `gpt-4.1*`: `cache_read = 0.25 * in_rate`, `cache_write = 1.00 * in_rate`; other `gpt-*`: `cache_read = 0.10 * in_rate`, `cache_write = 1.00 * in_rate`.
       - Default fallback (other models): `cache_read = 0.10 * in_rate`, `cache_write = 1.00 * in_rate`.
     - Catalog matching order (for both `custom_pricing_catalog` and built-in `MODEL_PRICING_PER_1M`): (1) exact lowercased `model`, (2) exact `normalize_canonical_model(model)`, (3) longest matching non-`"default"` substring key (case-insensitive), (4) `"default"` (built-in only).
     - Complete `cost_source` enum: `"custom_pricing" | "provider" | "pricing_table" | "estimated" | "missing"`.
     - Precedence:
       1. `telemetry_source == "missing"` -> `cost = 0.0`, `cost_source = "missing"`.
       2. `telemetry_source == "estimated"` -> compute with resolved rates, `cost_source = "estimated"`.
       3. `pricing_override is not None` or `custom_pricing_catalog` matches `model` -> compute with override/custom rates, `cost_source = "custom_pricing"`.
       4. `provider_cost_usd is not None` -> `round(provider_cost_usd, 6)`, `cost_source = "provider"`.
       5. Built-in `MODEL_PRICING_PER_1M` with cache multipliers -> `cost_source = "pricing_table"`.
     - In `estimate_cost_usd(model, prompt_tokens, completion_tokens, *, cache_read_tokens=0, cache_creation_tokens=0, uncached_input_tokens=None, pricing_override=None, custom_pricing_catalog=None) -> float`: when `uncached_input_tokens is None`, compute `uncached = max(0, prompt_tokens - cache_read_tokens - cache_creation_tokens)` (so total `prompt_tokens` is never double-charged and existing 3-argument callers stay 100% identical).

5. **Concurrency-Safe Antigravity Transcript Attribution & Output Synchronization (`adapters.py`, `runner.py`)**:
   - Maintain `_CLAIMED_TRANSCRIPTS_LOCK = threading.Lock()` and `_CLAIMED_TRANSCRIPTS: set[str] = set()`.
   - `BaseToolAdapter.execute()` accepts `concurrent_mode: bool = False`. When `concurrent_mode=True`, suppress raw unlocked `print(...)` calls for step lines and heartbeats inside `execute()` and route step updates exclusively via `step_callback`.
   - Track per-invocation `owned_conv_key: str | None = None`:
     - If `brain_dir is not None` or `not concurrent_mode`: preserve existing single-run scanning behavior.
     - If `concurrent_mode` and `brain_dir is None`: a candidate conversation directory is eligible ONLY if `conv_key == owned_conv_key`, OR (`conv_key not in pre_existing_convs` AND `conv_key not in _CLAIMED_TRANSCRIPTS` AND transcript text contains `str(worktree_path)` or `str(worktree_path.resolve())`). On first match, atomically check-and-add `conv_key` to `_CLAIMED_TRANSCRIPTS` under `_CLAIMED_TRANSCRIPTS_LOCK` and assign `owned_conv_key = conv_key`. Subsequent live polls and post-exit fallback scans continue matching `owned_conv_key` while blocking all other workers.

6. **Polyglot Test Runner Parser (`telemetry.py`), Cached Baseline & `failure_reason` (`runner.py`)**:
   - `parse_test_runner_details(output: str, exit_code: int) -> dict[str, Any]` strips ANSI escape codes (`\x1b\[[0-9;]*[A-Za-z]`) first, then detects in order:
     1. `junit_xml`: ONLY when stripped output begins with `<?xml`, `<testsuite`, or `<testsuites`, or parses cleanly as a single XML document whose root tag is `testsuite` or `testsuites` (never by loose substring match inside Python/JS stack traces). Extract `<testcase classname="..." name="...">` -> `f"{classname}::{name}"` (or `name`). `<skipped>` testcases are excluded from pass/fail counts; testcases containing `<failure>` or `<error>` go to `failed_tests`; remaining go to `passed_tests`.
     2. `go_test`: JSONL lines with `"Action"` in `("pass", "fail")` and non-empty `"Test"` -> `f"{Package}::{Test}"` (or `Test`); or `go test -v` lines `--- PASS: TestName (0.00s)` / `--- FAIL: TestName (0.01s)` with trailing duration `(0.00s)` stripped.
     3. `cargo_test`: lines `test <path> ... (ok|FAILED)` (node ID `<path>`) + summed `test result: (ok|FAILED). (\d+) passed; (\d+) failed;` across test binaries.
     4. `vitest` / `jest`: `Tests` summary line (distinct from `Test Files` / `Test Suites`) + verbose `✓`/`√`/`×`/`✕` test lines with trailing duration `(4 ms)` / `(0.1s)` stripped.
     5. `pytest`: final summary line summing `(\d+)\s+passed` for passed and summing BOTH `(\d+)\s+failed` AND `(\d+)\s+errors?` for failed; per-test node IDs from `path::node (PASSED|FAILED|ERROR)` (stripping trailing `[ 50%]`) and short summary `(PASSED|FAILED|ERROR) path::node`.
     6. `unittest`: `Ran (\d+) tests?` + `failures=(\d+)` + `errors=(\d+)` summary; per-test lines `<test_name> (<qualname>) ... (ok|FAIL|ERROR)` -> node ID `f"{qualname}"` (or `f"{qualname}::{test_name}"` when `qualname` does not end with `test_name`).
     7. `generic`: `(1, 0)` if `exit_code == 0` else `(0, 1)`.
   - Non-zero exit floor: if `exit_code != 0` and parsed `tests_failed == 0`, set `tests_failed = 1`.
   - `parse_test_runner_output(output: str, exit_code: int) -> tuple[int, int]` returns `(details["tests_passed"], details["tests_failed"])`.
   - Per-task baseline pass (`BenchmarkOrchestrator._get_or_compute_baseline(task)`):
     - Controlled by `self.run_baseline: bool = True`. Protected by per-task `threading.Lock` so under `--concurrency N`, baseline executes at most ONCE per task.
     - Invoked lazily ONLY inside the `patch_ok is True` branch (skipped when `tool_exit_code == 127`, `patch_ok is False`, `self.run_baseline is False`, or all jobs for the task are cached).
     - If baseline `apply_patch` fails or `self.run_baseline is False`: baseline is `None` (`regression_delta = 0`, `fail_to_pass_* = 0`, `pass_to_pass_* = 0`).
     - Regression & F2P/P2P formula when baseline exists:
       - Node-ID completeness guard: enter exact node-ID set-diff mode ONLY when `(baseline["tests_passed"] == 0 or len(baseline["passed_tests"]) == baseline["tests_passed"])` AND `(run["tests_passed"] == 0 or len(run["passed_tests"]) == run["tests_passed"])` AND `(bool(baseline["passed_tests"]) or bool(baseline["failed_tests"]))`.
         - `P2P_set = set(baseline["passed_tests"])`, `F2P_set = set(baseline["failed_tests"])`, `run_passed = set(run["passed_tests"])`.
         - `regression_delta = len(P2P_set - run_passed)`.
         - `fail_to_pass_passed = len(F2P_set & run_passed)`, `fail_to_pass_total = len(F2P_set)`.
         - `pass_to_pass_passed = len(P2P_set & run_passed)`, `pass_to_pass_total = len(P2P_set)`.
       - Aggregate fallback (e.g. non-verbose `pytest -q` where passing tests print dots without node IDs):
         - `regression_delta = max(0, baseline["tests_passed"] - run["tests_passed"])`.
         - `pass_to_pass_total = baseline["tests_passed"]`, `pass_to_pass_passed = min(baseline["tests_passed"], run["tests_passed"])`.
         - `fail_to_pass_total = baseline["tests_failed"]`, `fail_to_pass_passed = baseline["tests_failed"] if (v_code == 0 and regression_delta == 0) else max(0, baseline["tests_failed"] - run["tests_failed"])`.
   - **`pass_at_1` & Ordered 7-Value `failure_reason` Classification (`runner.py`)**:
     - Enum values: `{"passed", "cli_missing", "patch_apply_failed", "timeout", "tool_error", "no_edits", "test_failed"}`.
     - Short-circuit on `exec_res["tool_exit_code"] == 127`: skip `apply_patch`, baseline, and verification (`v_code = 127`, `tests_passed = 0`, `tests_failed = 0`, `regression_delta = 0`, `pass_at_1 = False`, `failure_reason = "cli_missing"`).
     - Otherwise, `pass_at_1 = patch_ok and (not exec_res["timed_out"]) and (not v_timed_out) and (v_code == 0) and (regression_delta == 0)`. Agent timeouts are strictly `pass_at_1 = False` (`failure_reason = "timeout"`), while post-kill `capture_diff_stats()`, `apply_patch()`, verification `test_cmd`, and forensic `agent.patch`/`verify.log` still execute for diagnostics (`tests_passed` / `tests_failed` recorded).
     - Deterministic precedence (first matching rule wins):
       1. `exec_res["tool_exit_code"] == 127` -> `"cli_missing"`
       2. `not patch_ok` -> `"patch_apply_failed"`
       3. `exec_res["timed_out"] or v_timed_out` -> `"timeout"`
       4. `pass_at_1 is True` -> `"passed"`
       5. `exec_res["tool_exit_code"] != 0 and (lines_added + lines_deleted == 0)` -> `"tool_error"`
       6. `lines_added + lines_deleted == 0` -> `"no_edits"`
       7. Otherwise -> `"test_failed"`
   - `runner.py` reads new keys from `parse_agent_telemetry()` using `.get(..., default)` so custom test doubles returning the original 10-key dictionary remain compatible.

7. **Content-Hashed Resume Cache, Supersede Semantics, Run IDs & Atomic Persistence (`runner.py`, `report.py`)**:
   - **`content_hash`**: first 16 lowercase hex chars of `hashlib.sha256` over `json.dumps(..., sort_keys=True, separators=(",", ":"))` containing:
     - `base_commit`, `prompt`, `test_patch_sha256` (SHA-256 of `test_patch.diff` bytes if present else `""`), `test_cmd` (`effective_test_cmd`), `lint_cmd` (`lint_cmd or []`), `timeout_seconds` (`entry.timeout_seconds or self.timeout_seconds`), `tool`, `model`, `command_template`, `argv` (`list(entry.argv) if entry.argv else None`), `env_sha256` (SHA-256 of sorted `entry.env` items — never stored in plaintext), `pricing` (`resolve_model_pricing(...)[:4]` 4 rate floats).
   - **Cache hit & supersede rules**:
     - Index existing records from `results.jsonl` by slot key `(r.meta.task, r.meta.config_id, r.meta.trial_index)`.
     - A job `(task_id, config_id, trial_index, content_hash)` is a cache hit iff an existing record for that slot has `r.meta.content_hash == content_hash` (non-empty) AND `r.correctness.failure_reason != "cli_missing"`.
     - When a pending job completes (whether first-run, invalidated `content_hash`, legacy empty `content_hash`, or retried `cli_missing`), it **replaces** any prior record occupying the same `(task_id, config_id, trial_index)` slot instead of appending a duplicate! Pre-existing records belonging to tasks/configs outside the current run remain preserved in original order after current-matrix records.
     - Deterministic sort order when writing `results.jsonl` and reports: current matrix records ordered by `(task_idx, config_idx, trial_index)`, followed by any unrelated pre-existing records in original load order.
   - **`benchmark_run_id` & `safe_run_id`**:
     - `benchmark_run_id = f"{entry.config_id}-{task.task_id}"` when `self.repeats == 1` and `trial_index == 1`, else `f"{entry.config_id}-{task.task_id}-t{trial_index}"`.
     - `safe_run_id`: replace characters outside `[A-Za-z0-9._-]` with `_`, strip leading/trailing `.` so `"."`/`".."` cannot occur, truncate base to 140 chars, and append `f"-{sha256(f'{entry.config_id}|{task.task_id}|{trial_index}').hexdigest()[:8]}"` (guaranteed unique, `<= 149` chars, strictly inside `(output_dir / "runs").resolve()` verified via `.relative_to()`).
     - Artifact files written under `output_dir / "runs" / safe_run_id`: `agent.patch`, `verify.log`, `stdout.log`, `stderr.log`; `meta.artifact_dir = f"runs/{safe_run_id}"`.
   - **Atomic persistence & multi-active `LIVE_STATUS.md`**:
     - Guard all mutations to `records_by_slot`, `results.jsonl`, `live.log`, `LIVE_STATUS.md`, `report.md`, `report.html`, and console `print()` with `_io_lock: threading.Lock`.
     - Write `results.jsonl`, `LIVE_STATUS.md`, `report.md`, and `report.html` atomically via sibling temp file (`<name>.<pid>.<tid>.tmp`) + `os.replace()`.
     - Key `LIVE_STATUS.md` board rows and `active_runs` map by `(task_id, config_id, trial_index)` so concurrent workers display all active runs simultaneously without overwriting one another.

8. **Fair Cohort Scoring, Statistics, Stratification & SVG Pareto Frontier (`report.py`)**:
   - Group summaries by `config_id = rec.meta.config_id or f"{rec.meta.tool}:{rec.meta.model}"`.
   - `is_telemetry_measured(source)`: `source not in ("estimated", "missing")`.
   - Split telemetry eligibility accurately:
     - `tok_eligible = (resolved > 0) and all(is_telemetry_measured(r.economics.telemetry_source) for r in resolved_runs)` (governs `min_tok` cohort reference and `tok_score`, which average `resolved_runs`).
     - `cprt_eligible = (resolved > 0) and all(is_telemetry_measured(r.economics.telemetry_source) for r in runs)` (governs `Lowest CPRT` badge and Pareto frontier eligibility, since `cprt_usd` sums cost across all runs).
   - Resolved-only scoring bases (`resolved_runs = [r for r in runs if r.correctness.pass_at_1]`):
     - If `resolved == 0`: `has_resolved_scores = False`; `speed_score = prec_score = tok_score = churn_score = hygiene_clean_score = composite_score = quality_score = 0.0`; `cprt_usd = None`; excluded from cohort bounds and winner badges (`⚖️ Contender` badge shown).
     - Cohort reference bounds across configs with `resolved > 0`:
       - `min_lat = min(max(0.01, s["resolved_avg_latency_sec"]) for s in resolved_summaries)`
       - `max_prec = max(max(0.01, s["resolved_avg_precision"]) for s in resolved_summaries)`
       - `min_tok = min(max(1, s["resolved_avg_total_tokens"]) for s in tok_eligible_summaries)` (if any)
       - `min_cprt = min(s["cprt_usd"] for s in cprt_eligible_summaries if s["cprt_usd"] is not None)` (if any)
     - Resolved config sub-scores (`resolved > 0`):
       - `speed_score = round(min(100.0, (min_lat / max(0.01, s["resolved_avg_latency_sec"])) * 100.0), 1)`
       - `prec_score = round(min(100.0, (s["resolved_avg_precision"] / max_prec) * 100.0), 1)`
       - `tok_score = round(min(100.0, (min_tok / float(max(1, s["resolved_avg_total_tokens"]))) * 100.0), 1)` if (`tok_eligible` and `min_tok is not None`) else `0.0` (rendered as `N/A (est.)`).
       - `churn_score = round(100.0 / (1.0 + abs(math.log(s["resolved_avg_churn"]))), 1)` if `s["resolved_avg_churn"] > 0` else `0.0`.
       - `hygiene_clean_score = round(max(0.0, 100.0 - ((s["total_regressions"] / max(1, s["repeats_observed"])) * 15.0) - ((s["total_lint_warnings"] / max(1, s["repeats_observed"])) * 10.0)), 1)` (equals existing `100 - 15*reg - 10*lint` when `repeats == 1` and avoids scaling penalties with `--repeats k`).
     - Dual-Angle Composites (matching existing `report.py:141-152` weights: Angle 1 `45/20/15/10/10`, Angle 2 `65/25/10`):
       - Angle 1: `0.45 * pass_score + 0.20 * speed_score + 0.15 * prec_score + 0.10 * tok_score + 0.10 * churn_score`
       - Angle 2: `0.65 * pass_score + 0.25 * churn_score + 0.10 * hygiene_clean_score`
     - Winners & zero-resolved rendering:
       - Select `winner_a1` and `winner_a2` strictly among configs with `resolved > 0` (comparing winner identity by `config_id`).
       - When `summaries` is non-empty and `winner_a1 is None` (zero configs resolved any task): render a neutral `"No configuration resolved any task"` banner while STILL rendering all scorecards (`⚖️ Contender` badges, `N/A` sub-scores, zero winner pills, zero `Lowest CPRT` pills).
   - Multi-trial statistics & Per-Task chart:
     - Wilson 95% CI ($z = 1.959963984540054$) over `k = resolved`, `n = runs`: `denom = 1 + z^2/n`, `center = (p + z^2/(2n))/denom`, `half = z*sqrt((p*(1-p) + z^2/(4n))/n)/denom`, clamped to `[0.0, 100.0]` rounded to 1 decimal.
     - Per-task trial groups `(c_t, n_t)` across $T$ distinct tasks: `pass_at_k_pct` (`c_t >= 1` fraction), `pass_pow_k_pct` (`c_t == n_t and n_t >= 1` fraction).
     - Per-Task HTML chart keys by `(task_id, config_id)`: for single trial shows exact latency/tokens/churn; for `n_t > 1` trials shows `c_t/n_t` pass count plus mean latency/tokens/churn across trials.
   - Stratified breakdown & language inference:
     - `load_task_catalog()` allowlists `{"short_id", "title", "difficulty", "summary", "criteria", "files", "category", "language"}`, defaults `category="other"`, and when `"language"` is omitted infers language from `meta["files"]` (stripping trailing `" (+more)"`, splitting on `,` and `|`, mapping file extensions `.py`->`python`, `.ts/.tsx`->`typescript`, `.js/.jsx/.mjs/.cjs`->`javascript`, `.go`->`go`, `.rs`->`rust`, `.java`->`java`, `.rb`->`ruby`, `.c/.cc/.cpp/.cxx/.h/.hpp`->`c_cpp`; breaking multi-language ties by highest count then alphabetical name; defaulting to `"unknown"`).
     - Aggregate `(resolved, runs, pass_rate_pct)` per `(config_id, bucket)` for `category`, `difficulty`, and `language`.
   - Pareto frontier (`compute_pareto_frontier(summaries) -> set[str]` returning Pareto-optimal `config_id` strings):
     - Eligible set: `s["resolved"] > 0 and s["cprt_usd"] is not None and s["cprt_eligible"]`.
     - Config $B$ is dominated iff there exists eligible $A$ with `A["pass_rate_pct"] >= B["pass_rate_pct"]` and `A["cprt_usd"] <= B["cprt_usd"]` and (`A["pass_rate_pct"] > B["pass_rate_pct"]` or `A["cprt_usd"] < B["cprt_usd"]`).
     - Inline offline `<svg>` scatter plot in `report.html`: when 0 eligible configs exist, render a clean empty-state `<p>` message; when `min_cprt == max_cprt` (single eligible config or identical/zero CPRT), pad X-axis to `[max(0.0, cprt * 0.8), max(0.01, cprt * 1.2)]` to prevent division-by-zero; escape ALL dynamic labels/tooltips/titles with `html.escape()` (also fixing pre-existing unescaped `best_models` in `report.py:528` and `r.meta.task` in `report.py:382`) and escape Markdown table cells with `_escape_md_cell()` (escaping `|` and replacing `\r`/`\n` with spaces).

### 3.4 API / CLI Contracts

#### CLI Subcommand `swe-ai-bench run` (v1.3 additive flags)
- Existing flags preserved: `--repo`, `--tasks-dir`, `--output-dir`, `--matrix`, `--test-cmd`, `--lint-cmd`, `--timeout` (default `600`, validated `1..86400`).
- New additive flags:
  - `--repeats <int>` (default `1`, validated `1..100`): Number of independent trials per `(task, config)`.
  - `--concurrency <int>` (default `1`, validated `1..64`): Maximum parallel worker threads executing independent runs.
  - `--pricing <Path>` (default `None`): Optional JSON file mapping model keys to `{"input", "output", "cache_read?", "cache_write?"}` USD per 1M tokens.
- Validation failures on `--matrix`, `--pricing`, `--timeout`, `--repeats`, `--concurrency`, `--test-cmd` (`shlex.split` syntax / non-empty), or `--lint-cmd` (`shlex.split` syntax / non-empty) print `Error: <reason>` to `stderr` and exit with code `2` before mining tasks or creating output directories.

#### Public Python Surface (Backward-Compatible Additions)
- `swe_ai_bench.models`: `MatrixEntry`, `RunMeta`, `CorrectnessMetrics`, `EconomicsMetrics`, `BenchmarkRunRecord`, `normalize_canonical_model(model: str) -> str`
- `swe_ai_bench.sandbox`: `WorktreeSandbox`, `run_command_in_worktree`
- `swe_ai_bench.adapters`: `BaseToolAdapter`, `AntigravityAdapter`, `ClaudeCodeAdapter`, `CodexAdapter`, `CommandTemplateAdapter(command_template: str | None = None, argv: tuple[str, ...] | list[str] | None = None)`, `create_adapter`
- `swe_ai_bench.telemetry`:
  - `MODEL_PRICING_PER_1M`
  - `resolve_model_pricing(model: str, pricing_override: dict[str, float] | None = None, custom_pricing_catalog: dict[str, dict[str, float]] | None = None) -> tuple[float, float, float, float, str]`
  - `estimate_cost_usd(model: str, prompt_tokens: int, completion_tokens: int, *, cache_read_tokens: int = 0, cache_creation_tokens: int = 0, uncached_input_tokens: int | None = None, pricing_override: dict[str, float] | None = None, custom_pricing_catalog: dict[str, dict[str, float]] | None = None) -> float`
  - `parse_agent_telemetry(stdout: str, stderr: str, edited_files: list[str], relevant_files: list[str], model: str, prompt_text: str = "", transcript_path: str | Path | None = None, worktree_path: str | Path | None = None, *, tool_exit_code: int = 0, pricing_override: dict[str, float] | None = None, custom_pricing_catalog: dict[str, dict[str, float]] | None = None) -> dict[str, Any]`
  - `parse_test_runner_details(output: str, exit_code: int) -> dict[str, Any]`
  - `parse_test_runner_output(output: str, exit_code: int) -> tuple[int, int]`
  - `is_telemetry_measured(source: str) -> bool`
- `swe_ai_bench.runner`: `BenchmarkOrchestrator` (default `timeout_seconds: int = 600`; new optional `__init__` params: `repeats: int = 1`, `concurrency: int = 1`, `pricing_overrides: dict[str, dict[str, float]] | None = None`, `run_baseline: bool = True`; `evaluate_single_run` new optional params: `trial_index: int = 1`, `content_hash: str = ""`, `concurrent_mode: bool = False`)
- `swe_ai_bench.report`: `generate_reports`, `load_records_from_jsonl`, `load_task_catalog`, `compute_pareto_frontier(summaries: list[dict[str, Any]]) -> set[str]`

---

## 4. Alternatives Considered & Trade-Offs

1. **Sandbox Isolation via `git archive` + `tarfile` Extraction**: Export the `base_commit` tree with `git archive --format=tar <sha>` and unpack into a fresh `git init` directory.
   - Rejected by author: `git archive` silently honors `.gitattributes` `export-ignore` rules, which frequently strip `tests/`, CI config, or fixture files from real repositories and break verification. `git read-tree` + `git checkout-index` with a private temporary `GIT_INDEX_FILE` and `GIT_WORK_TREE` exports 100% of tracked files at `base_commit`, stays completely read-only on `repo/.git`, and avoids `.git/worktrees` lock contention under `--concurrency N`.

2. **Sandbox Isolation via Local `git clone --local` + `git reset --hard` + `git gc --prune=now`**: Clone the source repository locally, check out `base_commit`, delete branches/tags/remotes, and garbage-collect unreachable objects.
   - Rejected by author: Slower I/O on large repositories, copies the entire `.git/objects` pack before pruning, and carries residual contamination risk if any ref, tag, note, or loose object survives pruning.

3. **Parallel Execution via `multiprocessing.ProcessPoolExecutor` instead of `ThreadPoolExecutor`**: Spawn Python worker processes for `--concurrency N`.
   - Rejected by author: Agent CLIs and verification test runners already execute as external OS subprocesses (each in its own process group with zero Python GIL contention). `ThreadPoolExecutor` avoids pickling constraints on callbacks, mocks, and `TaskSpec` objects, enables trivial per-task baseline sharing (`threading.Lock` + in-memory cache) and atomic `results.jsonl` / `LIVE_STATUS.md` updates, and stays cleanly testable in `unittest`.

---

## 5. Risks, Failure Modes & Mitigations

| Risk / Failure Mode | Impact | Mitigation |
| :--- | :--- | :--- |
| Concurrent `agy` timeouts in shared default brain directory misattributing another worker's transcript | Corrupted token counts and turn telemetry across concurrent workers | Under `concurrent_mode=True`, require exact stdout `conversation_id` OR unique `worktree_path` content match plus per-invocation `owned_conv_key` and atomic `_CLAIMED_TRANSCRIPTS` lock; never guess by `mtime` alone when `concurrency > 1`. |
| Concurrent sandboxes sharing `repo_path/.venv` symlink racing on editable `.pth` files | Editable install path corruption during parallel teardown or `uv` invocations | Serialize `_restore_parent_venv_editable_pths()` with `_VENV_PTH_LOCK`; isolate `PYTHONPATH` per sandbox via `run_command_in_worktree()` (`sandbox/src` + `sandbox` prepended); document shared `.venv` mutability as a known constraint when running non-container `--concurrency > 1`. |
| Baseline test command slow or broken on a misconfigured repo | Adds overhead or crashes runner before matrix execution | Run baseline lazily at most once per task inside `patch_ok is True` (guarded by per-task `threading.Lock` and cached across all configs/trials); skip on `cli_missing`, `patch_apply_failed`, `run_baseline=False`, or cached tasks; fall back cleanly to `regression_delta=0` when baseline cannot establish passing tests. |
| Untrusted `id`, `label`, or `task_id` causing path traversal in `runs/<run_id>/` or XSS in HTML/SVG reports | Writes outside `output_dir` or script injection in `report.html` | Reject `.`/`..` in `MatrixEntry.id`, sanitize `safe_run_id` strictly to `[A-Za-z0-9._-]` with hash suffix and verify `.resolve().relative_to()`, escape all dynamic HTML/SVG strings with `html.escape()` (fixing `report.py:528` & `382`), and escape Markdown cells (`|` and newlines). |
| Legacy `results.jsonl` files or existing tests missing new fields (`config_id`, `telemetry_source`, `cache_read_tokens`, `failure_reason`) | `TypeError` on `from_dict()` or broken report generation | Provide defaults on all new dataclass fields, backfill `config_id`/`label`/`canonical_model` in `RunMeta.__post_init__()`, filter unknown keys in `from_dict()`, read new telemetry dict keys with `.get()` in `runner.py`, and treat `"unknown"` legacy `telemetry_source` as measured while excluding `"estimated"` and `"missing"`. |
| Unbounded `--concurrency` or `--repeats` exhausting host file descriptors or API rate limits | Host OOM, FD exhaustion, or runaway API spend | Bound CLI validation (`1 <= concurrency <= 64`, `1 <= repeats <= 100`, `1 <= timeout <= 86400`), default both `--repeats` and `--concurrency` to `1`, and ensure every sandbox cleans up via `with` context managers even on exceptions. |
| Live `agy --output-format json` stdout schema evolving to include `cache_read_tokens` | Double-counting prompt cache tokens if summed from both stdout and transcript | Track stdout and transcript usage buckets separately and apply the exclusive precedence merge rule (never add stdout + transcript together). |

---

## 6. Policy, Security & Quality Constraints

Security evaluation against `.agents/skills/secure-api-design/checklist.md`:
- `SEC-01`–`SEC-06`: **N/A** (local single-user CLI tool; no HTTP endpoints, multi-tenant auth, or session cookies).
- `SEC-07`: **pass** — Strict JSON schema validation in `_load_matrix_file()` and `_load_pricing_file()` rejects unknown keys, `.`/`..` in `id`, whitespace-only `argv[0]`, wrong types, bool-as-int, NaN/Inf, negative pricing, and conflicting `command_template`+`argv`.
- `SEC-08`: **pass** — Explicit upper/lower bounds enforced on `id` (128 chars), `label` (160 chars), `timeout_seconds` (`1..86400`), `--repeats` (`1..100`), `--concurrency` (`1..64`), and sanitized `safe_run_id` (`<= 149` chars).
- `SEC-09`: **pass** — Zero `shell=True`, zero `eval`; `CommandTemplateAdapter` tokenizes template before single-pass substitution, `argv` passes direct argument arrays, `CodexAdapter` passes `--` before positional prompt, Git rev parsing uses `--end-of-options`, and all HTML/SVG dynamic fields are escaped via `html.escape()`.
- `SEC-10`: **pass** — Patch targets stay confined via `_resolve_safe_worktree_target()`; per-run artifact directories (`runs/<safe_run_id>/`) are sanitized and verified with `Path.resolve().relative_to()` inside `output_dir/runs/`.
- `SEC-11`: **N/A** (tool makes no direct outbound HTTP requests; configured local agent CLIs manage their own API endpoints).
- `SEC-12`: **pass** — Only stdlib `json.loads` and safe `xml.etree.ElementTree.fromstring` (with malformed XML caught cleanly and zero `pickle`/`yaml.load`) are used.
- `SEC-13`: **N/A** (no server endpoints; client-side parallelism is explicitly bounded by `--concurrency 1..64`).
- `SEC-14`: **pass** — Every agent execution and verification command enforces explicit `timeout_seconds` with safe POSIX process-group cleanup (`pgid` captured before signaling, `SIGTERM` -> catch `TimeoutExpired(1.0s)` -> `SIGKILL`, never signaling post-reap).
- `SEC-15`: **N/A** (no signup/checkout/password-reset flows).
- `SEC-16`: **pass** — Zero hardcoded API keys, credentials, or workstation paths; `entry.env` values are hashed inside `content_hash` and never logged in plaintext to `results.jsonl`, `LIVE_STATUS.md`, or reports.
- `SEC-17`: **pass** — CLI validation errors (including `--test-cmd`/`--lint-cmd` quoting errors) emit concise `Error: ...` messages without Python tracebacks; `meta.artifact_dir` stores relative paths (`runs/<safe_run_id>`) with zero PII or workstation paths.
- `SEC-18`–`SEC-20`: **N/A** (no stored user PII database, TLS server, or browser CORS/cookies).
- `SEC-21`: **pass** — All CLI validation failures exit consistently with code `2` and `Error: <message>` on `stderr`.
- `SEC-22`: **N/A** (no server auth audit log; per-run forensic artifacts provide deterministic local run auditability).
- `SEC-23`: **pass** — All new CLI flags and Python function signatures are documented in §3.4 with backward-compatible defaults.
- `SEC-24`: **pass** — Zero external runtime dependencies added (pure Python 3.14+ stdlib).

Additional Quality Gates:
- [x] **Anti-Contamination**: Verified via `git rev-list --all --count == 1` and `git show <future_sha>` failure inside `WorktreeSandbox`.
- [x] **Deterministic Concurrency**: Zero race conditions on `results.jsonl`, `LIVE_STATUS.md`, `runs/<id>/`, `.venv` `.pth` cleanup, or baseline computation under `--concurrency N`.
- [x] **Backward Compatibility**: Existing `matrix.json`, `results.jsonl`, `matrix=[]` in `BenchmarkOrchestrator.__init__()`, `_spy_parse` mock dict, and existing tests remain compatible; only unit tests that explicitly asserted old broken/pre-v1.3 contracts (`test_adapter_command_construction` for prompt splitting and plain-text Claude CLI, and `test_create_adapter_public_surface_only` for unsupported `codex`) are updated to the hardened v1.3 contracts.

---

## 7. Adversarial Review & Sign-Off

- **Spec Gate Verdict**: [x] PASSED by `adversarial-review` (stateless Goldfish review; 2 passes, `C-01`/`C-02` aligned on 2026-12-10)
- **Sign-off**: [x] Approved by @cc4i on 2026-12-10 (mirrors front matter)
- **Ready for Stage 2b (Plan)**: `docs/plans/2026-12-10-benchmark-matrix-hardening-plan.md`

---

## 8. Amendment A1: Live-Verify Benchmark Validity Fixes

**Trigger**: The Stage 3 live E2E run against a real polyglot monorepo scored 0/4 although isolated sequential re-verification proved all 4 agent patches correct (TASK-004: 5/5 hidden tests pass; TASK-010: 30/30 once hidden-test keyword names map onto the agent's signature). Root causes: (A) every sandbox root was named `workspace`, so target repos deriving per-checkout resources (test database names, lock files) from the checkout directory shared one resource across all sandboxes; (B) agent background processes survived the agent process-group kill and held that shared resource during baseline and verification; (C) shared `.venv` editable installs made sandbox code import workspace packages from the parent checkout at `HEAD`; (D) the miner dropped the `## Expected Interface` hint whenever the function name appeared in the commit text; (E) agents spent the strict 600 s budget on repository-mandated full-suite verification.

**Policy decisions (human)**: Fix on this branch as an amendment. Keep strict timeout-as-fail with the `600` s default and instruct agents in the prompt to run targeted tests only.

### 8.1 Contracts (Zero-Decision)

- **A1-1 Unique sandbox root name (`sandbox.py`)**: `WorktreeSandbox.__enter__()` sets `self.worktree_path = self._parent_tmp / f"swebench_{secrets.token_hex(4)}"`, regenerating the token while the name equals `self.repo_path.name`. The literal `workspace` root name is removed.
- **A1-2 Agent process-tree reaping (`sandbox.py`, `runner.py`)**:
  - `WorktreeSandbox` exposes `run_token: str` (`secrets.token_hex(8)`, set in `__init__`) and `RUN_TOKEN_ENV = "SWE_AI_BENCH_RUN_TOKEN"`.
  - `WorktreeSandbox.reap_processes() -> list[int]` discovers live PIDs (excluding `os.getpid()`) whose current working directory resolves inside `worktree_path.resolve()` OR whose environment contains `SWE_AI_BENCH_RUN_TOKEN=<run_token>`. Discovery: Linux reads `/proc/<pid>/cwd` and `/proc/<pid>/environ`; macOS parses `lsof -n -P -w -d cwd -Fpn` and `ps -E -ww -axo pid=,command=`; a missing tool yields no matches from that source. Each match receives `SIGTERM` on its whole process group (`os.killpg`) only when the group leader (`pgid`) is itself a matched PID and the group differs from the harness's own group (`os.getpgrp()`); otherwise only the matched PID is signalled. Survivors after `1.0` s receive `SIGKILL` under the same rule. Returns the matched PIDs.
  - `runner.evaluate_single_run()` passes `{SWE_AI_BENCH_RUN_TOKEN: run_token}` in the agent env and calls `sandbox.reap_processes()` immediately after `adapter.execute()` returns (timed out or not), before diff capture, baseline, lint, and verification. `WorktreeSandbox.__exit__()` calls `reap_processes()` before deleting the sandbox.
- **A1-3 Sandbox-local workspace packages (`sandbox.py`, `runner.py`)**: `sandbox_editable_paths(worktree_path: Path) -> list[str]` reads `<worktree>/.venv` (symlink to the parent `.venv`), derives `parent_repo = venv.resolve().parent`, scans `lib/python*/site-packages/*.pth`, keeps lines that are absolute paths (skipping blank lines and lines starting with `import`), resolves each, and when it lies strictly inside `parent_repo` maps it to `worktree_path / rel`, keeping it only if that directory exists (ordered, de-duplicated). `run_command_in_worktree()` sets `PYTHONPATH = [<wt>/src?, <wt>, *editable_paths, <existing>]`; the agent env sets `PYTHONPATH = [*editable_paths, <existing>]` when `editable_paths` is non-empty.
- **A1-4 `verification_error` class (`telemetry.py`, `runner.py`, `report.py`)**:
  - `detect_verification_env_error(output: str, exit_code: int) -> str` returns `""` or a reason: exit code `126`/`127` -> `"test command not executable"`; output containing `_pytest.outcomes.Exit` -> `"test session aborted by pytest.exit"`; output containing `INTERNALERROR>` -> `"test runner internal error"`.
  - Baseline: `_compute_baseline_for_task()` attaches `env_error` to the parsed details. A baseline with non-empty `env_error` is never stored in the per-task cache (the next configuration retries it) and makes the run `failure_reason = "verification_error"`.
  - Run verification: a non-empty `detect_verification_env_error(v_out, v_code)` makes the run `verification_error`.
  - `failure_reason` precedence becomes 8 values: `cli_missing` -> `patch_apply_failed` -> `timeout` -> `verification_error` -> `passed` -> `tool_error` -> `no_edits` -> `test_failed`. `verification_error` forces `pass_at_1 = False`.
  - Resume cache never treats `verification_error` (like `cli_missing`) as a completed hit.
  - Reports exclude `verification_error` records from summaries, scorecards, stratified tables, and Pareto, list them in the Per-Task matrix, and print `Excluded from scoring: N run(s) with verification_error (environment failure, re-run to retry).` when `N > 0`.
- **A1-5 Source-only churn (`sandbox.py`, `runner.py`)**: `capture_diff_stats()` additionally returns `file_numstat: list[tuple[str, int, int]]`. `diff_churn_score` uses only files where `miner._is_test_path(path)` is `False` (the classifier that builds `ground_truth.diff`). `lines_added` / `lines_deleted` keep counting all files.
- **A1-6 Harness version in `content_hash` (`runner.py`)**: `HARNESS_SCHEMA_VERSION = "2026-12-10.a1"` joins the `content_hash` payload as `harness_schema`; the payload's `prompt` is the effective agent prompt (A1-7).
- **A1-7 Harness execution constraints in the agent prompt (`runner.py`)**: The agent receives `task.prompt.rstrip() + "\n\n" + HARNESS_CONSTRAINTS_TEMPLATE.format(timeout_seconds=effective_timeout) + "\n"`, where the template is:

  ```text
  ## Benchmark Execution Constraints
  - Hard wall-clock limit: {timeout_seconds} seconds. Work still running at the limit is discarded and the run is scored as a failure.
  - Verify with targeted tests only: run the specific test files or test IDs that cover your change. Do not run the full test suite, repository-wide type checks, or repository-wide linters, even if repository documentation asks for them.
  - Run every command in the foreground. Do not start background or long-running processes.
  - Stop as soon as the targeted tests pass.
  ```

- **A1-8 Diagnostic visibility in reports (`report.py`)**: The Per-Task matrix (Markdown Section 6 and HTML) renders `timeout (tests pass)` as the failure label when `failure_reason == "timeout"`, `verification_exit_code == 0`, `tests_failed == 0`, and `tests_passed > 0`, and adds an `F2P` column rendering `fail_to_pass_passed/fail_to_pass_total` (`-` when the total is `0`).
- **A1-9 Interface hint suppression (`miner.py`)**: For Python signatures, `_extract_expected_interfaces()` suppresses a new public symbol only when its name AND every parameter name (excluding `self`/`cls`) appear in the commit text. Non-Python signatures keep the name-only rule.
- **A1-10 Verification-stat stripping (`miner.py`)**: After trailer stripping, the mined problem context drops lines matching `(?i)\b\d+\s+(?:passed|failed|skipped|xfailed|xpassed|errors?)\b|\bratchet\s+\d+\s*/\s*\d+\b|\b(?:ruff|mypy|eslint|tsc|lint)\s+(?:is\s+)?clean\b` and collapses resulting runs of blank lines.

### 8.2 Acceptance Criteria (Gherkin)

#### Scenario A1.1: Sandboxes never share checkout-derived resources
```gherkin
Given two WorktreeSandbox instances entered concurrently on the same repository
Then their worktree_path names differ, start with "swebench_", and never equal "workspace" or the repository directory name
```

#### Scenario A1.2: Detached agent processes are reaped before verification
```gherkin
Given an agent command that spawns a detached process (new session) sleeping inside the sandbox and then exits or times out
When evaluate_single_run() returns
Then the detached process is no longer alive
And a process outside the sandbox that carries neither the run token nor a sandbox cwd is untouched
```

#### Scenario A1.3: Sandbox code imports sandbox workspace packages
```gherkin
Given a parent .venv editable .pth pointing at <repo>/packages/pkg_a
When a verification command inside the sandbox imports pkg_a
Then pkg_a.__file__ resolves inside the sandbox worktree, not the parent repository
```

#### Scenario A1.4: Environment failures are classified, retried, and excluded from scoring
```gherkin
Given a test command whose output contains "_pytest.outcomes.Exit"
When the baseline or the run verification executes
Then failure_reason equals "verification_error", pass_at_1 is False, the baseline is not cached, the resume cache re-executes the slot on the next run, and reports exclude the record from scoring while listing it in the Per-Task matrix
```

#### Scenario A1.5: Churn ignores agent-written tests and the prompt carries execution constraints
```gherkin
Given an agent that edits 2 source lines and adds 40 lines under tests/ for a task with ground_truth_lines_changed=2
Then diff_churn_score equals 1.0 while lines_added counts all 42 changed lines
And the prompt delivered to the agent ends with "## Benchmark Execution Constraints" naming the effective timeout
And changing HARNESS_SCHEMA_VERSION changes content_hash
```

#### Scenario A1.6: Mined prompts keep interface hints and drop verification stats
```gherkin
Given a commit whose message names a new function but none of its parameters, and ends with "Backend suite 5727 passed / 36 skipped, ratchet 865/865, ruff clean."
When mine-tasks builds the prompt
Then "## Expected Interface" lists the full signature
And the verification-stat line is absent from the prompt
```

### 8.3 Risks

| Risk | Mitigation |
| :--- | :--- |
| Reaping kills an unrelated process | Match only on sandbox-resolved cwd or the per-run random token; never signal the harness's own process group. |
| Unique sandbox names leave one test database per sandbox in target repos that create DBs per checkout | Documented in `README.md` as a target-repo side effect; this is required for isolation. |
| Agents ignore the targeted-test instruction | Strict timeout still applies; reaping and `verification_error` prevent stray processes from corrupting scores. |

### 8.4 Sign-Off

- **Amendment approval**: [x] Directed by @cc4i on 2026-12-10 in chat: "Current code has issue, so it should be fix here rather than a new intent. Keep strict 600 s and tell agents in the prompt to run targeted tests only." Contracts A1-1..A1-10 implement the prioritized fix list from the live-verify investigation that @cc4i reviewed.

---

## 9. Amendment A2: Sandbox Agent-Control Isolation, Hook-Denial Telemetry & Go/Merge Miner Hardening

**Trigger**: Live E2E benchmarking against a Go multi-module repository with active AI-native SDLC guards scored 0/10 because: (A) 6 of 10 runs were blocked at edit time by the target repository's own `.agents/hooks.json` `PreToolUse` safety guard (requiring an active approved plan in `docs/plans/` when all plans at `base_commit` were already `status: shipped`); (B) runs blocked by hooks that only wrote a draft plan/spec file under `docs/` were misclassified as `test_failed` instead of exposing hook denials; (C) target repositories with `AGENTS.md`/`CLAUDE.md`/`GEMINI.md` interactive approval rules conflict with single-shot autonomous benchmarking; (D) `mine-tasks --history-mode auto` duplicated single-commit PRs with their merge commits; (E) Go `--auto-test-cmd` emitted `go test <pkgs>` without `-v` (losing granular per-test `go_test` node IDs); and (F) long-subject zero-body commits escaped `sparse_commit_message` warnings.

**Policy decision (human)**: Fold into `feat/benchmark-matrix-hardening` as Amendment A2.

### 9.1 Contracts (Zero-Decision)

- **A2-1 Sandbox Agent-Control Isolation with Pre-Verify Restore (`sandbox.py`)**:
  - Export `SANDBOX_ISOLATION_MODES: tuple[str, ...] = ("hooks", "full", "none")`.
  - Extend `WorktreeSandbox.__init__(..., *, isolation: str = "none", exempt_paths: Collection[str] | None = None)`. Validate `isolation in SANDBOX_ISOLATION_MODES` (else raise `ValueError`). Normalize `exempt_paths` to relative POSIX paths. Track `self.isolated_paths: list[str]`.
  - Control surfaces:
    - `_HOOK_JSON_FILES = (".agents/hooks.json", "_agents/hooks.json", ".gemini/hooks.json")`
    - `_SETTINGS_HOOK_FILES = (".claude/settings.json", ".claude/settings.local.json")`
    - `_FULL_ISOLATION_FILES = ("AGENTS.md", "CLAUDE.md", "GEMINI.md", "DSH.md", ".cursorrules", ".github/copilot-instructions.md")`
    - `_FULL_ISOLATION_DIRS = (".agents", "_agents", ".claude", ".cursor/rules")`
  - Inside `WorktreeSandbox.__enter__()`, immediately after `git checkout-index -a -f` and before `git init` / `git add -f -A` / `git commit "Base snapshot"`:
    - Back up original bytes and permissions (or symlink target via `os.readlink` without dereferencing symlinks) to `self._parent_tmp / "stashed_controls"` (outside `worktree_path`). Any path listed in `exempt_paths` is never isolated.
    - In `"hooks"` mode: remove non-exempt files in `_HOOK_JSON_FILES`; for non-exempt files in `_SETTINGS_HOOK_FILES`, parse JSON and remove the `"hooks"` key (writing back remaining non-hook keys when non-empty, removing the file when empty or malformed, and leaving untouched when no `"hooks"` key is present). Set `git config core.hooksPath /dev/null` inside the sandbox after `git init`.
    - In `"full"` mode: apply `"hooks"` plus stash and remove non-exempt entries in `_FULL_ISOLATION_FILES` and recursively inside `_FULL_ISOLATION_DIRS` (handling symlinks cleanly and pruning empty directories).
    - In `"none"` mode: leave the checkout untouched.
  - Because isolation happens before the initial `Base snapshot` commit, `git status` is clean during agent execution and `capture_diff_stats()` records zero spurious diff lines.
  - `WorktreeSandbox.restore_isolated_controls(skip_paths: Collection[str] | None = None) -> list[str]` restores every stashed file/symlink (recreating parent directories and file mode) unless listed in `skip_paths`, clears internal stash state, and returns the sorted list of restored relative paths.
  - Read-only helper `detect_active_user_hooks(home_dir: Path | None = None) -> list[str]` inspects `~/.gemini/config/hooks.json` (any top-level entry with `enabled != False` and non-empty `PreToolUse`/`PreInvocation`/`Stop`) and `~/.claude/settings.json` (non-empty `"hooks"` dict) without modifying any file.
- **A2-2 Autonomous Prompt Override, Orchestrator Wiring & Schema Version (`runner.py`)**:
  - Bump `HARNESS_SCHEMA_VERSION = "2026-12-11.a2"`.
  - Append one bullet to `HARNESS_CONSTRAINTS_TEMPLATE` (before the final stop bullet):
    `- Autonomous benchmark mode: implement the change directly without waiting for human confirmation or creating/updating workflow artifacts (intents, specs, plans, roadmaps, index/feature-map docs, git branches, commits, or PRs), even if repository instructions (AGENTS.md, CLAUDE.md, or agent rule files) require them. Follow only repository code-architecture, safety, and coding-style rules.`
  - Add `sandbox_isolation: str = "hooks"` to `BenchmarkOrchestrator.__init__()` (validated against `SANDBOX_ISOLATION_MODES`) and include `"sandbox_isolation": self.sandbox_isolation` in `_compute_run_content_hash()`.
  - In `evaluate_single_run()`: extract `exempt_paths` from `task.test_patch_path` and `task.ground_truth_patch_path` via `_extract_patch_reset_targets()`, pass `isolation=self.sandbox_isolation, exempt_paths=exempt_paths` to `WorktreeSandbox`, and call `sandbox.restore_isolated_controls(skip_paths=edited_files)` immediately after `capture_diff_stats()` and before `lint_cmd`, `apply_patch()`, and `test_cmd`. `_compute_baseline_for_task()` always uses `isolation="none"`.
  - At `run_all()` startup, print the active isolation mode when `sandbox_isolation != "none"` and emit a read-only warning if `detect_active_user_hooks()` returns active host hook configs.
- **A2-3 CLI Flag (`cli.py`)**:
  - Add `--sandbox-isolation {hooks,full,none}` (default `hooks`) to `swe-ai-bench run` and forward to `BenchmarkOrchestrator`.
- **A2-4 Hook-Denial Telemetry & `hook_blocked` Classification (`models.py`, `telemetry.py`, `runner.py`, `report.py`)**:
  - Add `hook_denials: int = 0` to `EfficiencyMetrics`.
  - In `parse_agent_telemetry()`, count `hook_denials` matching pre-tool hook denial patterns across non-`PLANNER_RESPONSE` transcript steps (at most 1 per step), falling back to `stderr` (and non-summary `stdout` lines when `not whole_stdout_parsed`) when no transcript was parsed. Return `"hook_denials"` in the telemetry dict.
  - Compute `source_code_edits` from `diff_stats["file_numstat"]` filtered by `miner.classify_changed_path(path) == "source_code"`. After `parse_agent_telemetry()`, when `hook_denials > 0`, `source_code_edits == 0`, and `failure_reason in ("tool_error", "no_edits", "test_failed")`, reclassify `failure_reason = "hook_blocked"` (9th classification value).
  - In `report.py:_failure_label()`, render `hook_blocked (N denials)` when `failure_reason == "hook_blocked"` and `hook_denials > 0`, and render `timeout (N hook denials)` when `failure_reason == "timeout"`, tests did not pass, and `hook_denials > 0`.
- **A2-5 Miner Hardening (`miner.py`)**:
  - `_infer_test_cmd()` for Go returns `["go", "test", "-v", *pkgs]`.
  - `mine_tasks_with_summary()` deduplicates candidates across history passes by skipping any candidate whose `(src_diff, test_diff)` SHA-256 fingerprint was already accepted OR any merge commit (`len(parents) > 1`) whose merged parent (`parents[1:]`) was already accepted.
  - Flag `"sparse_commit_message"` whenever `not stripped_body` (regardless of subject character length).

### 9.2 Acceptance Criteria (Gherkin)

#### Scenario A2.1: Hooks isolation neutralizes repo hooks during execution and restores them before verification
```gherkin
Given a repository containing .agents/hooks.json, .claude/settings.json (with "hooks" and non-hook keys), and AGENTS.md
When WorktreeSandbox is entered with isolation="hooks"
Then .agents/hooks.json is absent, .claude/settings.json omits "hooks" while preserving non-hook keys, AGENTS.md remains present, and git status is clean
And when restore_isolated_controls() runs before verification
Then .agents/hooks.json and the original .claude/settings.json are restored byte-for-byte
```

#### Scenario A2.2: Full isolation handles directories and symlinks cleanly while honoring exempt_paths
```gherkin
Given a repository with AGENTS.md, .agents/hooks.json, .claude/skills symlinked to ../.agents/skills, and an exempt path .agents/custom.txt
When WorktreeSandbox is entered with isolation="full" and exempt_paths=[".agents/custom.txt"]
Then AGENTS.md, .agents/hooks.json, and .claude/skills are removed while .agents/custom.txt remains
And restore_isolated_controls() restores AGENTS.md, .agents/hooks.json, and the .claude/skills symlink
```

#### Scenario A2.3: Hook-blocked runs are detected and never misclassified as normal test failures
```gherkin
Given an agent transcript containing 2 "tool call denied by pre-tool hook: SDLC Policy Violation" steps where the agent wrote only docs/plans/draft.md
When evaluate_single_run() finishes
Then efficiency.hook_denials equals 2, correctness.failure_reason equals "hook_blocked", and report.md renders "hook_blocked (2 denials)"
```

#### Scenario A2.4: Autonomous prompt override and sandbox_isolation invalidate resume cache cleanly
```gherkin
Given a task and matrix entry
Then build_agent_prompt() includes the autonomous benchmark mode override bullet
And changing sandbox_isolation between "hooks", "full", and "none" changes _compute_run_content_hash()
```

#### Scenario A2.5: Miner emits go test -v, deduplicates PR merges, and flags zero-body commits
```gherkin
Given a Go repository with a single-commit PR merged via a merge commit and a zero-body commit with a 90-character subject
When mine-tasks runs with --history-mode auto --auto-test-cmd
Then the merged PR is selected once (not duplicated), test_cmd starts with ["go", "test", "-v"], and the zero-body commit carries the "sparse_commit_message" warning
```

### 9.3 Risks

| Risk | Mitigation |
| :--- | :--- |
| Target repo verification tests check that `.agents/hooks.json` or `.claude/settings.json` exists | `restore_isolated_controls()` restores exact original files and symlinks after `capture_diff_stats()` and before `apply_patch()` / `test_cmd`; task-modified paths are auto-exempted. |
| Symlinks inside `.claude/` (e.g., `.claude/skills -> ../.agents/skills`) broken during `full` isolation | Stash symlinks via `os.readlink()` without dereferencing and restore via `os.symlink()`. |
| Host-global hooks outside the repository (`~/.gemini/config/hooks.json`) still fire | Never mutate host user configs; emit a read-only pre-flight warning via `detect_active_user_hooks()` and surface `hook_denials` in telemetry/reports. |

### 9.4 Sign-Off

- **Amendment approval**: [x] Directed by @cc4i on 2026-12-11 in chat: "fold this into the current feat/benchmark-matrix-hardening". Contracts A2-1..A2-5 implement the sandbox isolation, hook-denial telemetry, and Go/merge miner design reviewed by @cc4i.
