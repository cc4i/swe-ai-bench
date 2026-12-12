---
slug: telemetry-accounting-explicit-model-pricing-and-harness-fairness
kind: spec
status: approved
approved_by: @cc4i
approved_on: 2026-12-12
---

# Spec: Telemetry Accounting, Explicit Model Pricing, and Harness Fairness

**Linked Intent**: [`2026-12-12-telemetry-accounting-explicit-model-pricing-and-harness-fairness-intent.md`](../intent/2026-12-12-telemetry-accounting-explicit-model-pricing-and-harness-fairness-intent.md)  
**Author**: `@cc4i` (with Architect)  
**Date**: `2026-12-12`  
**Target Milestone**: `v1.6.0`

---

## 1. Overview & Scope

- **Summary**: Eliminates seven compounding telemetry, pricing, harness-isolation, and cross-CLI parity distortions across `swe-ai-bench` (`antigravity`/`agy`, `claude-code`/`claude`, and `codex`/`codex-cli`) without modifying external CLI binaries or relaxing strict benchmark correctness gates.
- **Target Users**: Benchmark operators executing multi-tool / multi-model SWE evaluations, AI/SWE platform engineers auditing harness fairness, and engineering leaders comparing pass rate, latency, and cost-per-resolved-task (`CPRT`).
- **In Scope**:
  1. Adapter- and arithmetic-aware normalization of inclusive vs. disjoint `thinking_tokens` / `reasoning_output_tokens`, plus separated diagnostic accounting in `BenchmarkRunRecord` and reports.
  2. Explicit 4-rate per-model USD pricing catalog (`MODEL_FULL_PRICING_PER_1M`) with current first-party `cache_read` rates, Anthropic `5m` (`1.25x`) vs. `1h` (`2.0x`) cache-write TTLs, Codex-family slugs (`gpt-5.3-codex`, `gpt-5.2-codex`), and backward-compatible `MODEL_PRICING_PER_1M`.
  3. Unmeasured Anthropic cache-write provenance tracking (`cache_write_unmeasured`), non-invasive transcript lower-bound estimation (`estimated_cache_write_tokens` from positive per-turn `cache_read_tokens` deltas), and opt-in `report --estimate-unmeasured-cache-writes`.
  4. Full telemetry parity for `ClaudeCodeAdapter` (`--output-format stream-json --verbose`, `message.id` deduplication, `result.modelUsage`, `ephemeral_1h_input_tokens` vs. `ephemeral_5m_input_tokens`, timeout/session-log recovery, and `tool_use` read tracking) and `CodexAdapter` (subset `cached_input_tokens` + disjoint `cache_write_input_tokens`, cumulative `turn.completed` guard, `$CODEX_HOME/sessions/**/rollout-*.jsonl` timeout fallback, `item.*` turn counting, and nested `file_change`/`command_execution` path extraction).
  5. Opt-in global user-environment isolation (`run --isolate-global-config`) orthogonal to repository `--sandbox-isolation` (`hooks|full|none`), using ephemeral sandbox-scoped home/config staging with non-symlink allowlisted auth copies and zero mutation of real `~/.gemini`, `~/.claude`, or `~/.codex`.
  6. Non-destructive `swe-ai-bench report --rescore` over saved archives and additive Tier 2 / Tier 4 report diagnostics (verified patches on timeout, thinking-token split, turn-1 vs. peak context, tool-call mix, and unmeasured cache-write provenance warnings).
- **Out of Scope**:
  - Modifying upstream `agy`, `claude`, or `codex` CLI binaries or provider billing APIs.
  - Live network price scraping or runtime dependencies outside Python 3.14+ stdlib.
  - Relaxing strict `pass_at_1 = False` failure semantics on agent or verification timeouts.
  - Re-implementing external web dashboards, BI servers, or Artificial Analysis test suites.

### Open-Question Resolution Matrix (Zero-Decision Summary)

| Intent §5 Open Question | Author-Decides Specification |
| :--- | :--- |
| **Q1. Inclusive vs. disjoint `thinking_tokens`** | Combine payload arithmetic (Priority 1), OpenAI sub-object schemas (Priority 2), and tool identity (`antigravity`/`agy`/`codex`/`codex-cli`) guarded by `raw_out >= thinking` (Priority 3); default disjoint otherwise. Always track `thinking_tokens` separately. |
| **Q2. Missing `cache_creation_tokens` on `agy` Anthropic runs** | Keep primary `estimated_cost_usd` strictly grounded (default `$0` surcharge) and flag `cache_write_unmeasured = True` in records and Tier 2.2 reports; compute lower-bound `estimated_cache_write_tokens` passively and allow opt-in sensitivity pricing via `report --estimate-unmeasured-cache-writes [--cache-write-ttl 5m\|1h]`. |
| **Q3. Global config isolation UX & default** | Add orthogonal opt-in boolean flag `run --isolate-global-config` (default `False`), preserving `SANDBOX_ISOLATION_MODES = ("hooks", "full", "none")`, tracked in `RunMeta.isolate_global_config` and `content_hash`. |
| **Q4. Retroactive re-scoring of existing archives** | Add non-destructive `swe-ai-bench report --rescore [--pricing ...]` (fail fast exit `2` if overwriting `--input` `results.jsonl`) re-parsing `runs/<safe_run_id>/stdout.log`, `stderr.log`, and `transcript.jsonl` when present or re-pricing existing token counts when absent. |
| **Q5. `v1.6.0` trajectory & timeout diagnostics** | Include separated `thinking_tokens`, `turn1_prompt_tokens`, `peak_prompt_tokens`, `tool_calls_read`/`edit`/`bash`/`other`, and Tier 2.1 verified-patch-on-timeout summary `(+K verified on timeout)` while keeping Tier 1 8-column layout and Angle 1/2 formulas intact. |
| **Q6. `claude` & `codex` streaming vs. log fallback** | Switch `ClaudeCodeAdapter` to `--output-format stream-json --verbose` with `message.id` dedup + final-`result` non-double-counting and read-only session JSONL fallback on empty stdout; keep `CodexAdapter` on `codex exec --json` plus `$CODEX_HOME/sessions/**/rollout-*.jsonl` fallback. |

---

## 2. User Stories & Acceptance Criteria (Gherkin Scenarios)

### Story 1: Inclusive vs. Disjoint Thinking-Token Normalization
**As a** benchmark operator comparing reasoning models across adapters  
**I want to** normalize `completion_tokens` accurately whether an adapter reports `thinking_tokens` inside `output_tokens` or disjointly  
**So that** Gemini and Codex reasoning tokens are never double-billed or hidden from diagnostic breakdowns.

#### Scenario 1.1: Inclusive `agy` usage passes arithmetic identity without double-counting
```gherkin
Given stdout from tool "antigravity" contains usage {"input_tokens": 154139, "output_tokens": 28181, "thinking_tokens": 17804, "total_tokens": 182320}
When parse_agent_telemetry runs with model "gemini-4-neon-high" and tool "antigravity"
Then completion_tokens equals 28181
And thinking_tokens equals 17804
And total prompt plus completion tokens equals 182320
```

#### Scenario 1.2: Inclusive adapter without `total_tokens` uses guarded tool identity
```gherkin
Given a JSON usage payload omits "total_tokens" and emits {"input_tokens": 10000, "output_tokens": 500, "thinking_tokens": 200}
When parse_agent_telemetry runs with tool "antigravity"
Then completion_tokens equals 500
And thinking_tokens equals 200
```

#### Scenario 1.3: Disjoint thinking tokens are summed accurately for non-inclusive providers
```gherkin
Given stdout from tool "custom" contains {"input_tokens": 10000, "output_tokens": 500, "thinking_tokens": 200, "total_tokens": 10700}
When parse_agent_telemetry runs with tool "custom"
Then completion_tokens equals 700
And thinking_tokens equals 200
```

#### Scenario 1.4: Inclusive adapter emitting raw_out smaller than thinking_tokens falls back safely
```gherkin
Given an edge-case payload without "total_tokens" has {"input_tokens": 1000, "output_tokens": 150, "thinking_tokens": 200} for tool "antigravity"
When parse_agent_telemetry runs
Then the arithmetic guard rejects inclusive subtraction because raw_out < thinking_tokens
And completion_tokens equals 350 and thinking_tokens equals 200
```

#### Scenario 1.5: Malformed or negative token values fail closed to zero
```gherkin
Given a usage payload contains {"input_tokens": -50, "output_tokens": true, "thinking_tokens": "abc"}
When _extract_usage_from_mapping processes the payload
Then negative and non-numeric boolean or string values normalize to 0
And no exception is raised
```

---

### Story 2: Explicit 4-Rate Model Pricing Catalog & 1-Hour Cache-Write TTL
**As a** platform engineer maintaining cost benchmarks across model generations  
**I want to** resolve built-in costs from explicit 4-rate USD tuples and TTL-aware cache-write rates  
**So that** 5% cache-read discounts and 1.25x/2.0x cache writes remain exact without stale vendor-prefix ratios.

#### Scenario 2.1: Explicit 5% cache-read pricing on Opus 5.5, Gemini 4 Neon, and Codex slugs
```gherkin
Given built-in catalog MODEL_FULL_PRICING_PER_1M
When resolve_model_pricing is called for "claude-opus-5-5", "gemini-4-neon-high", and "gpt-5.3-codex"
Then "claude-opus-5-5" resolves to (4.00, 20.00, 0.20, 5.00, "pricing_table")
And "gemini-4-neon-high" resolves to (3.00, 15.00, 0.15, 3.00, "pricing_table")
And "gpt-5.3-codex" resolves to (1.75, 14.00, 0.175, 1.75, "pricing_table")
```

#### Scenario 2.2: Split 5-minute and 1-hour Anthropic cache-write billing
```gherkin
Given an Anthropic run on "claude-opus-5-5" with uncached_input_tokens=10000, cache_read_tokens=0, cache_creation_tokens=30000, cache_creation_1h_tokens=10000, and completion_tokens=1000
When estimate_cost_usd prices the 20000 remaining 5m cache-write tokens at $5.00/M and 10000 1h tokens at $8.00/M
Then uncached cost is $0.04, 5m write cost is $0.10, 1h write cost is $0.08, output cost is $0.02, and total cost equals $0.24
```

#### Scenario 2.3: Partial user `--pricing` override uses fallback multipliers without breaking custom catalogs
```gherkin
Given a user supplies a pricing override {"input": 10.0, "output": 20.0} for model "custom-claude-opus" without cache keys
When resolve_model_pricing runs
Then default fallback multipliers supply cache_read=1.00 and cache_write=12.50 with rate_source="custom_pricing"
```

#### Scenario 2.4: Reject invalid or unknown keys in `--pricing` configuration fail-fast
```gherkin
Given a user supplies --pricing JSON containing {"claude-opus-5-5": {"input": 4.0, "output": 20.0, "bad_key": 1.0}} or negative "cache_write_1h": -1.0
When CLI validation parses the pricing configuration before running tasks
Then validation rejects the payload and exits with code 2 before any sandbox or agent command executes
```

---

### Story 3: Unmeasured Cache-Write Provenance & Opt-In Sensitivity Estimation
**As a** benchmark analyst auditing Anthropic runs executed under `agy`  
**I want to** see explicit provenance flags when cache writes were folded into `input_tokens` and optionally estimate sensitivity bounds at report time  
**So that** primary reported costs stay strictly empirical while hidden cache-write surcharges remain visible.

#### Scenario 3.1: `agy` Anthropic run flags unmeasured cache writes without altering primary cost
```gherkin
Given a measured non-provider-cost Anthropic run on "opus-5.5-high" with uncached_input_tokens=140000, cache_read_tokens=2000000, cache_creation_tokens=0, and per-turn transcript cache_read deltas summing to 115000
When parse_agent_telemetry completes with estimate_unmeasured_cache_writes=False
Then cache_write_unmeasured is True
And estimated_cache_write_tokens equals 115000
And primary estimated_cost_usd bills uncached_input_tokens at 1.0x input ($4.00/M) with zero synthetic surcharge
And Tier 2.2 displays a cache-write-unmeasured provenance indicator
```

#### Scenario 3.2: Opt-in `report --estimate-unmeasured-cache-writes` transfers lower-bound writes without double-counting
```gherkin
Given the saved BenchmarkRunRecord from Scenario 3.1 in results.jsonl
When the operator runs swe-ai-bench report --input src/results.jsonl --output-dir sensitivity_out --estimate-unmeasured-cache-writes --cache-write-ttl 1h
Then sensitivity_out/results.jsonl shifts min(uncached_input_tokens, estimated_cache_write_tokens) from uncached_input_tokens to cache_creation_tokens and cache_creation_1h_tokens
And sets cache_write_unmeasured to False while preserving estimated_cache_write_tokens as historical bound
And total prompt_tokens remains unchanged
And estimated_cost_usd adds only the incremental surcharge (cw_1h_rate - in_rate) * 115000 / 1M ($0.46)
And cost_source reflects "+cache_write_est"
```

#### Scenario 3.3: Runs with provider cost or explicit cache writes do not trigger unmeasured warning
```gherkin
Given a Claude Code run with cost_source="provider" and cache_creation_tokens=15000, or a Gemini run on "gemini-4-neon" where cache_write equals 1.0x input
When parse_agent_telemetry evaluates cache_write_unmeasured
Then cache_write_unmeasured is False
And estimated_cache_write_tokens equals 0
```

---

### Story 4: Claude Code (`claude`) Adapter Telemetry Parity
**As a** benchmark operator comparing `claude-code` against `agy` and `codex`  
**I want to** capture streamed step tool-uses, multi-model `modelUsage`, 5m vs. 1h cache writes, and timeout recovery cleanly  
**So that** `claude-code` reports identical navigation, turn, and cost precision without double-counting.

#### Scenario 4.1: `stream-json --verbose` deduplicates assistant messages and ignores double-counting against `result`
```gherkin
Given ClaudeCodeAdapter invokes "claude" with "--output-format stream-json --verbose"
And stdout contains two assistant JSONL lines sharing message.id="msg_01" (streaming intermediate and final usage), one assistant tool_use Read on "src/auth.py", one Bash call, and a final result line with total_cost_usd=0.095, num_turns=3, modelUsage for two models, and usage.cache_creation={"ephemeral_5m_input_tokens": 10000, "ephemeral_1h_input_tokens": 5000}
When parse_agent_telemetry parses stdout
Then tokens are NOT summed twice across assistant steps and the final result
And prompt/cache/output tokens reflect total multi-model usage from modelUsage
And cache_creation_1h_tokens equals 5000 and cache_creation_tokens equals 15000
And files_inspected includes "src/auth.py" and edited files, tool_calls_read >= 1, and tool_calls_bash >= 1
And cost_source equals "provider" at $0.095 unless custom --pricing is active
```

#### Scenario 4.2: Timeout before final `result` recovers streamed `assistant` lines or session JSONL
```gherkin
Given a timed-out Claude Code run emits three assistant NDJSON events before SIGTERM, or emits empty stdout after writing a valid session log under the matching Claude project dir
When parse_agent_telemetry evaluates the run
Then telemetry recovers deduplicated assistant message usage (last entry per unique message.id), turn counts, context trajectory, and tool calls
And telemetry_source is "native" (when streamed from stdout) or "transcript" (when read from session JSONL), never degrading to "estimated" when usage exists
```

#### Scenario 4.3: Malformed truncated final stream line and unsafe `session_id` path traversal are safely ignored
```gherkin
Given stdout ends with a truncated partial JSON line from mid-kill SIGTERM or a crafted session_id="../outside"
When parse_agent_telemetry runs
Then invalid JSON lines are skipped without raising errors
And unsafe session_id values are rejected by _is_safe_conversation_id before filesystem lookup
```

---

### Story 5: OpenAI Codex CLI (`codex`) Adapter Telemetry Parity
**As a** benchmark operator evaluating OpenAI Codex models  
**I want to** extract accurate turn counts, per-model Codex pricing, nested file inspections, cache writes, and rollout timeout logs  
**So that** Codex runs do not collapse turns to `1`, drop timeout telemetry, or miscompute uncached input.

#### Scenario 5.1: Simultaneous subset `cached_input_tokens` and disjoint `cache_write_input_tokens` normalize accurately
```gherkin
Given Codex turn.completed emits usage {"input_tokens": 100000, "cached_input_tokens": 80000, "cache_write_input_tokens": 5000, "output_tokens": 1200, "reasoning_output_tokens": 400}
When _extract_usage_from_mapping normalizes the payload
Then cache_read_tokens equals 80000, cache_creation_tokens equals 5000, and uncached_input_tokens equals max(0, 100000 - 80000 - 5000) = 15000
And completion_tokens equals 1200 (reasoning_output_tokens=400 tracked separately, not added twice)
```

#### Scenario 5.2: Cumulative multi-turn `turn.completed` guard prevents multi-prompt overcounting
```gherkin
Given Codex stdout contains two turn.completed events where turn 2 usage is monotonically >= turn 1 on all counters (input_tokens 40000 -> 95000, cached_input_tokens 20000 -> 70000, output_tokens 300 -> 800)
When parse_agent_telemetry reconciles multi-turn usage for tool "codex"
Then cumulative usage snapshots are collapsed to the final monotonic snapshot (95000 input, 70000 cached, 800 output) rather than summed to 135000
```

#### Scenario 5.3: Timeout rollout log fallback, turn counting, and nested `item.completed` path extraction
```gherkin
Given a timed-out Codex run emits stdout containing thread.started {"thread_id": "0194-abc"}, item.completed command_execution {"command": "cat src/app.py tests/test_app.py"}, and zero turn.completed events
And "$CODEX_HOME/sessions/2026/12/12/rollout-2026-12-12T00-00-00-0194-abc.jsonl" contains token_count info.total_token_usage and last_token_usage records
When CodexAdapter.execute recovers the rollout path and parse_agent_telemetry parses stdout plus rollout transcript
Then token counts are recovered from total_token_usage with telemetry_source="transcript"
And total_turns reflects actual agent steps/calls rather than defaulting to 1
And files_inspected includes "src/app.py" and "tests/test_app.py" without executing shell commands
```

---

### Story 6: Opt-In Global Environment Isolation (`--isolate-global-config`)
**As a** benchmark operator comparing models cleanly against external industry baselines  
**I want to** isolate workstation-global skills, rules, plugins, hooks, and MCP configs behind `--isolate-global-config`  
**So that** clean runs do not inject 40k–66k initial context tokens while leaving my real home configuration untouched.

#### Scenario 6.1: `--isolate-global-config` isolates global customization while preserving auth across `agy`, `claude`, and `codex`
```gherkin
Given real home contains user skills, rules, plugins, hooks, and mcp_config.json under ~/.gemini, ~/.claude, and ~/.codex plus real auth files
When the operator executes swe-ai-bench run with --isolate-global-config --sandbox-isolation full
Then WorktreeSandbox creates a 0700 ephemeral isolation root outside real $HOME
And AntigravityAdapter receives isolated HOME, XDG_CONFIG_HOME, ANTIGRAVITY_BRAIN_DIR, 0600 non-symlink copies of allowlisted .gemini auth/identity files only, and "--disable-slash-commands" (zero skills/rules/plugins/MCP)
And ClaudeCodeAdapter retains auth access while passing '--setting-sources ""' (under --sandbox-isolation full; 'project' under hooks; 'project,local' under none), '--strict-mcp-config --mcp-config <empty_mcp.json>', and '--disable-slash-commands'
And CodexAdapter receives CODEX_HOME=<ephemeral_dir> containing only allowlisted 0600 auth.json and an empty mcp_servers config.toml
And runner.py suppresses the active-user-hooks warning when isolate_global_config is True and copies any captured brain/session transcript into runs/<safe_run_id>/transcript.jsonl before sandbox exit removes the ephemeral dir
And real ~/.gemini, ~/.claude, and ~/.codex files remain byte-for-byte unmodified
```

#### Scenario 6.2: Auth symlink or missing auth file is handled safely without leaking host files
```gherkin
Given an allowlisted auth path in real home is a symbolic link pointing outside home, or is absent
When global isolation prepares the ephemeral config directory
Then symbolic links are skipped rather than dereferenced
And missing optional auth files do not crash sandbox setup
```

#### Scenario 6.3: Cache isolation check (`content_hash`) separates isolated and non-isolated runs
```gherkin
Given identical task and matrix entry executed once with isolate_global_config=False and once with isolate_global_config=True
When BenchmarkOrchestrator computes content_hash
Then the two content_hash values differ so cached un-isolated runs never satisfy isolated runs
```

---

### Story 7: Non-Destructive `--rescore` & v1.6.0 Report Diagnostics
**As a** benchmark operator with saved `bench-results/*/results.jsonl` and `runs/*/stdout.log` archives  
**I want to** rescore existing archives non-destructively and view timeout-passing-test and trajectory diagnostics in reports  
**So that** prior runs can be audited accurately without re-spending LLM budget or mutating source evidence.

#### Scenario 7.1: Non-destructive `report --rescore` re-parses saved logs into a separate output directory
```gherkin
Given an archive directory archive_v15/ containing results.jsonl and runs/<safe_run_id>/stdout.log
When the operator runs swe-ai-bench report --input archive_v15/results.jsonl --output-dir rescored_v16 --rescore
Then rescored_v16/results.jsonl, rescored_v16/report.md, and rescored_v16/report.html are created
And all correctness fields, hygiene fields, wall_clock_seconds, timed_out, and pre-existing efficiency fields (except newly parsed tool_calls_* from archive logs) match archive_v15/results.jsonl identically
And completion_tokens, cache_read_tokens, cache_write_unmeasured, estimated_cost_usd, telemetry_source, cost_source, thinking_tokens, cache_creation_1h_tokens, turn1_prompt_tokens, peak_prompt_tokens, and estimated_cache_write_tokens reflect v1.6.0 normalization and pricing
And Tier 2.2 shows the unmeasured cache-write warning for any run still carrying cache_write_unmeasured=True
And parse_agent_telemetry never reads host brain or session logs outside archive_v15 during --rescore
And archive_v15/results.jsonl remains unmodified
```

#### Scenario 7.2: Reject in-place overwrite and `artifact_dir` path traversal during `--rescore`
```gherkin
Given the operator passes --rescore with --output-dir pointing to the same directory as --input, or a record in results.jsonl has artifact_dir="../../etc"
When report --rescore executes
Then overlapping input and output paths fail fast with exit code 2
And unsafe artifact_dir values fail path containment checks and fall back cleanly to standalone token repricing without reading files outside input_path.parent
```

#### Scenario 7.3: Tier 2 & Tier 4 report diagnostics surface timeout-verified patches, context growth, tool mix, and legacy compatibility
```gherkin
Given a mix of v1.6.0 records (including a timed-out run with tests passing and zero regressions) and pre-v1.6.0 records lacking diagnostic fields
When generate_reports renders report.md and report.html
Then Tier 1 keeps strict pass_at_1 = False on timeouts and unchanged 8-column Angle 1/Angle 2 leaderboard parity
And Tier 2.1 appends "(+K verified on timeout)" beside Pass@1 when applicable
And Tier 2.3 renders Context (T1 / Peak) and Tool Mix (R/E/B) for v1.6.0 records and "-" for legacy records missing those metrics
```

---

## 3. Architecture & Interface Contracts

### 3.1 System Architecture Diagram (Mermaid)

```mermaid
flowchart TB
    CLI["CLI Entrypoint (cli.py)<br/>run / report --rescore"] --> Orchestrator["BenchmarkOrchestrator (runner.py)<br/>content_hash + Artifact Persistence"]

    subgraph TrustZoneRealHome["Host User Home (Read-Only Allowlist)"]
        RealAuth["~/.gemini, ~/.claude, ~/.codex auth files"]
        RealCustoms["User Skills / Rules / Plugins / MCP (Blocked when isolated)"]
    end

    subgraph SandboxBoundary["Ephemeral Sandbox Boundary (sandbox.py)"]
        Worktree["WorktreeSandbox Git Snapshot (0700 root)"]
        IsoHome["Isolated Global Config Dir (when --isolate-global-config)<br/>0600 non-symlink auth copies + empty MCP"]
        RepoCtrl["Repo Control Neutralizer (hooks | full | none)"]
    end

    subgraph HarnessCLIs["Untrusted Child CLI Subprocesses"]
        AgyCLI["Antigravity CLI (agy --output-format json)"]
        ClaudeCLI["Claude Code CLI (claude stream-json --verbose)"]
        CodexCLI["Codex CLI (codex exec --json)"]
    end

    subgraph TelemetryAndReport["Telemetry, Pricing & Reporting (telemetry.py / models.py / report.py)"]
        Adapters["CLI Adapters (adapters.py)<br/>Transcript & Rollout Discovery"]
        Parser["Telemetry Normalizer (telemetry.py)<br/>Dedup, Inclusive Thinking, Cache Provenance"]
        Pricing["Explicit 4-Rate Pricing Catalog + 1h TTL"]
        Rescorer["Rescore Engine + 4-Tier Report Renderer (report.py)"]
    end

    RealAuth -->|"allowlisted copy (skip symlinks)"| IsoHome
    Orchestrator --> SandboxBoundary
    IsoHome --> HarnessCLIs
    RepoCtrl --> Worktree
    Worktree --> HarnessCLIs
    HarnessCLIs -->|"stdout / stderr / brain & rollout JSONL"| Adapters
    Adapters -->|"persists runs/<id>/transcript.jsonl pre-cleanup"| Orchestrator
    Adapters --> Parser
    Pricing --> Parser
    Parser --> Orchestrator
    Orchestrator -->|"results.jsonl + runs/<id>/*"| Rescorer
```

### 3.2 Sequence Diagram for Complex Flows (Mermaid)

```mermaid
sequenceDiagram
    autonumber
    actor Operator
    participant CLI as "cli.py"
    participant Runner as "BenchmarkOrchestrator"
    participant Sandbox as "WorktreeSandbox"
    participant Adapter as "CLI Adapter (agy / claude / codex)"
    participant Telemetry as "telemetry.py"
    participant Report as "report.py"

    alt Subcommand: swe-ai-bench run [--isolate-global-config]
        Operator->>CLI: swe-ai-bench run --isolate-global-config ...
        CLI->>CLI: Validate matrix, pricing, flags (exit 2 on error)
        CLI->>Runner: run_all()
        Runner->>Sandbox: __enter__(isolation, isolate_global_config=True)
        Sandbox->>Sandbox: Export base_commit + apply repo control isolation
        Sandbox->>Sandbox: Provision 0700 isolated config dir (0600 auth allowlist copies, no symlinks)
        Runner->>Adapter: execute(worktree, extra_env=agent_env(tool=...), isolate_global_config, sandbox_isolation, mcp_config_path)
        Adapter-->>Runner: {stdout, stderr, timed_out, tool_exit_code, transcript_path}
        Runner->>Runner: Copy transcript_path -> runs/<safe_run_id>/transcript.jsonl before teardown
        Runner->>Sandbox: reap_processes(), capture_diff_stats(), restore_isolated_controls(), verify
        Sandbox-->>Runner: __exit__() cleans ephemeral sandbox & isolated home dirs
        Runner->>Telemetry: parse_agent_telemetry(..., transcript_path=persisted_or_raw, tool=entry.tool)
        Telemetry-->>Runner: Normalized tokens, thinking split, tool mix, context peaks, explicit cost
        Runner->>Report: generate_reports(records, output_dir)
    else Subcommand: swe-ai-bench report --rescore [--pricing ...]
        Operator->>CLI: swe-ai-bench report --input src/results.jsonl --output-dir out --rescore
        CLI->>CLI: Reject if out/results.jsonl resolves to src/results.jsonl (exit 2)
        CLI->>Report: load_records_from_jsonl(input) + rescore_records(...)
        Report->>Report: Check meta.artifact_dir confined under input.parent (no .. or symlink escape)
        alt Archive logs present under confined runs/<safe_run_id>/
            Report->>Telemetry: parse_agent_telemetry(stdout.log, stderr.log, transcript.jsonl, tool, model)
        else Standalone results.jsonl
            Report->>Telemetry: Re-price preserved tokens with explicit catalog / --pricing / opt-in CW estimate
        end
        Report-->>CLI: Write out/results.jsonl, out/report.md, out/report.html (input untouched)
    end
```

### 3.3 Data Models, Pricing Catalog & Schemas

#### A. Explicit Built-In Pricing Catalog (`src/swe_ai_bench/telemetry.py`)

Preserve `MODEL_PRICING_PER_1M: dict[str, tuple[float, float]]` derived directly from `MODEL_FULL_PRICING_PER_1M` for external backward compatibility:

- `MODEL_FULL_PRICING_PER_1M: dict[str, tuple[float, float, float, float]]` stores `(input, output, cache_read, cache_write)` USD per 1M tokens (`33` keys total: `31` existing keys + `gpt-5.3-codex` immediately after `gpt-5.4`, and `gpt-5.2-codex` immediately after `gpt-5.2-pro` for longest-prefix matching before `gpt-5.2` and `gpt-5`):
  - `claude-opus-5-5`, `claude-opus-5.5`, `claude-opus`, `opus-5-5`, `opus-5.5`: `(4.00, 20.00, 0.20, 5.00)`
  - `claude-sonnet-5-5`, `claude-sonnet-5.5`, `claude-sonnet`, `sonnet-5-5`, `sonnet-5.5`: `(2.00, 10.00, 0.10, 2.50)`
  - `claude-haiku-5-5`, `claude-haiku-5.5`, `claude-haiku`, `haiku-5-5`, `haiku-5.5`: `(0.10, 0.50, 0.005, 0.125)`
  - `claude-opus-4-6`: `(5.00, 25.00, 0.50, 6.25)`
  - `claude-sonnet-4-6`: `(3.00, 15.00, 0.30, 3.75)`
  - `gemini-4-carbon`: `(4.00, 20.00, 0.20, 4.00)`
  - `gemini-4-neon`: `(3.00, 15.00, 0.15, 3.00)`
  - `gemini-4-hydrogen`: `(1.50, 7.50, 0.075, 1.50)`
  - `gemini-3.8-flash`, `gemini-flash`: `(0.75, 3.75, 0.075, 0.75)`
  - `gemini-3.5-flash-lite`: `(0.30, 2.50, 0.03, 0.30)`
  - `gemini-3.1-pro`, `gemini-pro`: `(2.00, 12.00, 0.20, 2.00)`
  - `gpt-5.4`: `(2.50, 15.00, 0.25, 2.50)`
  - `gpt-5.3-codex`: `(1.75, 14.00, 0.175, 1.75)`
  - `gpt-5.2-pro`: `(21.00, 168.00, 21.00, 21.00)`
  - `gpt-5.2-codex`: `(1.75, 14.00, 0.175, 1.75)`
  - `gpt-5.2`: `(1.75, 14.00, 0.175, 1.75)`
  - `gpt-5`: `(1.25, 10.00, 0.125, 1.25)`
  - `gpt-4.1`: `(2.00, 8.00, 0.50, 2.00)`
  - `default`: `(2.50, 10.00, 0.25, 2.50)`
- `MODEL_CACHE_WRITE_1H_PRICING_PER_1M: dict[str, float]` maps every Anthropic model key in `MODEL_FULL_PRICING_PER_1M` to `2.0 * input` USD/1M (`8.00` for Opus 5.5, `4.00` for Sonnet 5.5, `0.20` for Haiku 5.5, `10.00` for Opus 4.6, `6.00` for Sonnet 4.6). Non-Anthropic built-in keys default 1h cache write to their 4-tuple `cache_write` rate (`1.0x` input).
- `MODEL_PRICING_PER_1M = {k: (v[0], v[1]) for k, v in MODEL_FULL_PRICING_PER_1M.items()}`.
- `_default_cache_multipliers(model_key)` retains `(0.10, 1.25)` for Anthropic prefixes, `(0.25, 1.00)` for `gpt-4.1`, and `(0.10, 1.00)` otherwise, and is invoked **only** when expanding partial user-supplied `--pricing` overrides (`pricing_override` or `custom_pricing_catalog`) that omit `cache_read`, `cache_write`, or `cache_write_1h`.
- Optional `--pricing` key `cache_write_1h`: finite non-negative float; when omitted in a custom entry, defaults to `round(input * 2.0, 6)` for Anthropic keys or `cache_write` for other models.

#### B. Token Normalization, Deduplication & Cache Provenance Contracts

1. **Thinking / Reasoning Token Disambiguation (`_extract_usage_from_mapping(src, *, tool="")`)**:
   - Compute `raw_in = _safe_nonneg_int(src.get("input_tokens") or src.get("prompt_tokens") or src.get("inputTokens"))`, `base_out = _safe_nonneg_int(src.get("output_tokens") or src.get("completion_tokens") or src.get("outputTokens"))`, `explicit_think = _safe_nonneg_int(src.get("thinking_tokens"))`, and check sub-objects `output_tokens_details.reasoning_tokens`, `completion_tokens_details.reasoning_tokens`, and top-level `reasoning_output_tokens`.
   - Classification priority (deterministic):
     - **Priority 1 (Arithmetic on `total_tokens`)**: If `total_tok = _safe_nonneg_int(src.get("total_tokens")) > 0`, `explicit_think > 0`, and `base_out >= explicit_think`: if `total_tok == raw_in + base_out` OR (`(disjoint_read + disjoint_create) > 0` and `total_tok == raw_in + disjoint_read + disjoint_create + base_out`), then **inclusive** (`completion = base_out`, `thinking = explicit_think`); else if `total_tok == raw_in + base_out + explicit_think` OR `total_tok == raw_in + disjoint_read + disjoint_create + base_out + explicit_think`, then **disjoint** (`completion = base_out + explicit_think`, `thinking = explicit_think`). When `base_out < explicit_think` and `total_tok` omits `explicit_think`, skip inclusive classification so reasoning tokens cannot make visible output negative.
     - **Priority 2 (OpenAI reasoning sub-keys)**: When `explicit_think == 0` and a positive `reasoning_sub` exists (`reasoning_output_tokens`, `output_tokens_details.reasoning_tokens`, or `completion_tokens_details.reasoning_tokens`), OpenAI API specifies output tokens include reasoning tokens (`completion = base_out`, `thinking = min(base_out, reasoning_sub)`).
     - **Priority 3 (Guarded adapter identity)**: When Priority 1/2 did not decide and `explicit_think > 0`: if `tool.lower().strip() in ("antigravity", "agy", "codex", "codex-cli")` and `base_out >= explicit_think`, treat as **inclusive** (`completion = base_out`, `thinking = explicit_think`); otherwise **disjoint** (`completion = base_out + explicit_think`, `thinking = explicit_think`).
2. **Independent `cache_read` vs. `cache_write` Normalization**:
   - Separate Anthropic `ephemeral_1h_input_tokens` and `ephemeral_5m_input_tokens` inside nested `cache_creation: dict`: if present, `disjoint_create_1h = _safe_nonneg_int(cc.get("ephemeral_1h_input_tokens"))`, `disjoint_create_5m = _safe_nonneg_int(cc.get("ephemeral_5m_input_tokens"))`, and `disjoint_create = max(_safe_nonneg_int(src.get("cache_creation_tokens") or src.get("cache_creation_input_tokens") or src.get("cacheCreationInputTokens") or src.get("cache_write_input_tokens")), disjoint_create_1h + disjoint_create_5m)`. Note: `cache_creation_tokens` stores **total** cache-write tokens (`5m + 1h`), while `cache_creation_1h_tokens` stores the `1h` subset billed at the `1h` rate; inside `estimate_cost_usd()`, clamp `c1h = min(c_create, max(0, cache_creation_1h_tokens))` so `5m_tokens = max(0, c_create - c1h)` is never negative.
   - Detect `disjoint_read` (`cache_read_tokens`, `cache_read_input_tokens`, `cacheReadInputTokens`) independently from `subset_read` (`cached_input_tokens`, `cached_content_token_count`, `prompt_tokens_details.cached_tokens`, `input_tokens_details.cached_tokens`):
     - Never let `disjoint_create > 0` suppress subtracting `subset_read`! Compute `c_read = disjoint_read` when `disjoint_read > 0`, else `(min(raw_in, subset_read) if raw_in > 0 else subset_read)` when `subset_read > 0`, else `0`.
     - Compute `uncached = raw_in - c_read` when `subset_read > 0 and disjoint_read == 0`, else `raw_in`; additionally when `disjoint_create > 0` comes from a `subset_read` payload (`cache_write_input_tokens` alongside `cached_input_tokens`, where `input_tokens` in Codex includes cached + cache writes + uncached), compute `uncached = max(0, raw_in - c_read - disjoint_create)` when `subset_read > 0 or tool_norm in ("codex", "codex-cli")`.
3. **Claude Code `stream-json --verbose` & Legacy JSON Extraction**:
   - Collect streamed `{"type": "assistant", "message": {"id": ..., "usage": ..., "content": [...]}}` events in order; deduplicate by `message.id` retaining the **last** usage snapshot per unique `message.id` (falling back to unique stream index when `message.id` is absent), and count distinct deduplicated `assistant` messages toward `total_turns` when no final `result` arrives (timeout recovery). Extract `message.content[].type == "tool_use"` tool calls and file/command path keys (`file_path`, `path`, `notebook_path`, `pattern`).
   - When a final `{"type": "result", ...}` object arrives (or legacy `--output-format json` single object), **prefer `result`** for token/cost totals (`s_*`) and NEVER add `result` totals on top of streamed `assistant` step sums, while still preserving streamed `assistant` events for per-turn `turn1_prompt_tokens`, `peak_prompt_tokens`, and `tool_calls_*`. Extract `session_id` (validated via `_is_safe_conversation_id`) for fallback discovery under `CLAUDE_CONFIG_DIR/projects/**/<session_id>.jsonl` (or `~/.claude/projects/**/<session_id>.jsonl`) only when stdout lacks usage and `allow_host_transcript_lookup` is `True`.
   - When stdout is completely empty (timeout kill before first flush), `ClaudeCodeAdapter.execute()` resolves the matching session JSONL in `$CLAUDE_CONFIG_DIR/projects` (or `~/.claude/projects`) using pre-existing snapshot diffing + worktree needle matching + `mtime >= wall_start - 1.0` protected by `_CLAIMED_TRANSCRIPTS_LOCK`; transcript line parsing inspects both `t_obj` and `t_obj["message"]` (`usage`, `id`, `content[]`).
   - When `result.modelUsage` is a non-empty dict of `{model_name: {inputTokens, outputTokens, cacheReadInputTokens, cacheCreationInputTokens, costUSD}}`, sum token components across all model entries into run totals; when `custom_pricing` or `pricing_override` applies, sum per-sub-model costs via `estimate_cost_usd(sub_model, ..., cache_creation_1h_tokens=sub_1h)` (routing `usage.cache_creation.ephemeral_1h_input_tokens` proportionally only on matching primary model entries when `len(modelUsage) > 1`, or exact when `len(modelUsage) == 1`), while keeping `provider_total_cost = obj.get("total_cost_usd")` when provider pricing applies.
4. **Codex Cumulative Guard, Rollout Fallback, Step Counting & Tool Mix**:
   - Count `turn.completed` events as cumulative snapshots vs. incremental deltas: for multiple `turn.completed` payloads from `tool in ("codex", "codex-cli")` (or matched by schema `cached_input_tokens` + `thread.started`), if every consecutive pair is component-wise non-decreasing `(in[i] >= in[i-1] and cr[i] >= cr[i-1] and out[i] >= out[i-1])`, take the **final** snapshot (`[-1]`) rather than summing cumulative counts; otherwise sum incremental deltas.
   - Discover `$CODEX_HOME/sessions/**/rollout-*.jsonl` (reading `env.get("CODEX_HOME")` from child `env` before `Path.home() / ".codex"`, scoped by validated `thread_id` in filename/`session_meta` or worktree-path needle match + `mtime >= wall_start - 1.0` protected by `_CLAIMED_TRANSCRIPTS_LOCK` when concurrent). Prefer the last `token_count.info.total_token_usage` snapshot when stdout lacks `turn.completed`; read `last_token_usage` entries for `turn1_prompt_tokens` and `peak_prompt_tokens`.
   - Compute `total_turns = max(turn_completed_count, codex_action_item_turns, rollout_api_turns)` where `codex_action_item_turns` counts distinct `item.completed` execution events (`agent_message`, `command_execution`, `file_change`, `mcp_tool_call`, `web_search`) and `rollout_api_turns` counts `token_count` / `response_item` turns in the rollout.
   - Extract file paths recursively from `item.completed.item` (`file_change.changes[].path`, `mcp_tool_call.arguments.{path,file,file_path,target}`, and safe tokenized relative file paths inside `command_execution.command` matching existing worktree paths when `worktree_path` exists on disk, or safe non-traversal relative path tokens with extensions/slashes when `worktree_path` is absent/offline during `--rescore` or unit tests).
   - **Canonical Tool-Call Categorization (`tool_calls_{read,edit,bash,other}`)**: always extracted from transcript/streamed tool calls even when `telemetry_source == "native"` uses summary stdout totals:
     - **Antigravity (`agy`)**: `read` = `{view_file, view_file_outline, view_code_item, read_file, grep_search, find_by_name, list_dir}`; `edit` = `{replace_file_content, multi_replace_file_content, write_to_file, edit_file, write_file}`; `bash` = `{run_command, command_status, send_command_input}`; all other tool calls -> `other`.
     - **Claude Code (`claude`)**: `read` = `{Read, View, Glob, Grep, LS}`; `edit` = `{Edit, Write, MultiEdit, NotebookEdit}`; `bash` = `{Bash}`; others -> `other`.
     - **Codex (`codex`)**: `edit` = `{file_change}`; `bash` = `{command_execution}`; `other` = `{mcp_tool_call, web_search}` (read-only shell commands inside `command_execution` populate `files_inspected` while counting as `bash` execution calls).
   - **Native-with-Transcript Merge Invariants**: always compute `turn1_prompt_tokens`, `peak_prompt_tokens`, `estimated_cache_write_tokens`, and `tool_calls_*` from per-turn transcript/streamed steps regardless of whether `s_*` or `t_*` supplies top-level token totals. In the existing `s_has_usage and s_cache_read == 0 and t_has_usage and t_cache_read > 0` fallback branch, select `thinking_tokens = t_think if t_out >= s_out else s_think`.
5. **Unmeasured Anthropic Cache-Write Provenance (`cache_write_unmeasured`)**:
   - Triggered when `is_telemetry_measured(telemetry_source)` and `_is_anthropic_model(model)` and `cache_read_tokens > 0` and `cache_creation_tokens == 0` and `cost_source != "provider"` and explicit rate lookup shows `cw_rate > in_rate` (so 1.25x/2.0x surcharge applies).
   - Passive lower-bound computation across ordered per-turn records (transcript steps, streamed `assistant` messages, or rollout `last_token_usage`): `cr_deltas = sum(max(0, cr[t] - cr[t-1]))`; `estimated_cache_write_tokens = min(uncached_input_tokens, cr_deltas)` (if transcript lacks per-turn `cache_read_tokens`, `0`).
   - Primary `estimated_cost_usd` adds **$0** unmeasured surcharge by default. When `--estimate-unmeasured-cache-writes` is active, transfer `est_cw = min(uncached_input_tokens, estimated_cache_write_tokens)` from `uncached_input_tokens` into `cache_creation_tokens` (and `cache_creation_1h_tokens` if `cache_write_ttl == "1h"`), set `cache_write_unmeasured = False` (retaining `estimated_cache_write_tokens`), recalculate `estimated_cost_usd` without double-counting, and suffix `cost_source` with `"+cache_write_est"`.

#### C. `BenchmarkRunRecord` Additive Fields & Backward Compatibility (`src/swe_ai_bench/models.py`)

All new fields carry deterministic defaults matching pre-`v1.6.0` records so `BenchmarkRunRecord.from_dict()` loads legacy `results.jsonl` without error:

- **`RunMeta`**: add `isolate_global_config: bool = False`.
- **`EfficiencyMetrics`**:
  - `tool_calls_read: int = 0`
  - `tool_calls_edit: int = 0`
  - `tool_calls_bash: int = 0`
  - `tool_calls_other: int = 0`
- **`EconomicsMetrics`**:
  - `thinking_tokens: int = 0`
  - `cache_creation_1h_tokens: int = 0`
  - `turn1_prompt_tokens: int = 0`
  - `peak_prompt_tokens: int = 0`
  - `cache_write_unmeasured: bool = False`
  - `estimated_cache_write_tokens: int = 0`

```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "title": "BenchmarkRunRecordV16Additions",
  "type": "object",
  "properties": {
    "meta": {
      "type": "object",
      "properties": {
        "isolate_global_config": { "type": "boolean" }
      }
    },
    "efficiency": {
      "type": "object",
      "properties": {
        "tool_calls_read": { "type": "integer", "minimum": 0 },
        "tool_calls_edit": { "type": "integer", "minimum": 0 },
        "tool_calls_bash": { "type": "integer", "minimum": 0 },
        "tool_calls_other": { "type": "integer", "minimum": 0 }
      }
    },
    "economics": {
      "type": "object",
      "properties": {
        "thinking_tokens": { "type": "integer", "minimum": 0 },
        "cache_creation_1h_tokens": { "type": "integer", "minimum": 0 },
        "turn1_prompt_tokens": { "type": "integer", "minimum": 0 },
        "peak_prompt_tokens": { "type": "integer", "minimum": 0 },
        "cache_write_unmeasured": { "type": "boolean" },
        "estimated_cache_write_tokens": { "type": "integer", "minimum": 0 }
      }
    }
  }
}
```

#### D. Report Aggregation & Rendering Additions (`src/swe_ai_bench/report.py`)

Additive keys in `_aggregate_groups()` (no changes to Tier 1 leaderboard 8-column header, Angle 1/Angle 2 weights, Pareto rules, or `cprt_eligible`/`tok_eligible` definitions):
- `verified_patch_on_timeout_runs: int`: count of scorable runs where `not r.correctness.pass_at_1 and r.correctness.failure_reason == "timeout" and r.correctness.verification_exit_code == 0 and r.correctness.regression_delta == 0 and r.correctness.tests_failed == 0 and r.correctness.tests_passed > 0`.
- `avg_thinking_tokens: int`, `avg_turn1_prompt_tokens: int`, `avg_peak_prompt_tokens: int`.
- `has_context_metrics: bool` (`any(r.economics.turn1_prompt_tokens > 0 or r.economics.peak_prompt_tokens > 0 for r in runs)`).
- `has_tool_mix_metrics: bool` (`any((r.efficiency.tool_calls_read + r.efficiency.tool_calls_edit + r.efficiency.tool_calls_bash + r.efficiency.tool_calls_other) > 0 for r in runs)`), plus `avg_tool_reads`, `avg_tool_edits`, `avg_tool_bash` (`float`).
- `cache_write_unmeasured_runs: int`, `total_estimated_cache_write_tokens: int`.

Rendering updates in both `report.md` and `report.html`:
- **Tier 2.1 `Pass@1` cell**: when `verified_patch_on_timeout_runs > 0`, append sub-detail `(+{K} verified on timeout)` while keeping strict Pass@1 count/percentage unchanged.
- **Tier 2.2 `Avg Tokens (In / Out)` & `Source`**: display `{in} / {out} (think {t})` when `avg_thinking_tokens > 0`; display `⚠ CW unmeasured` provenance tag (with lower-bound token count when `total_estimated_cache_write_tokens > 0`) when `cache_write_unmeasured_runs > 0`.
- **Tier 2.3**: append columns `Context (T1 / Peak)` and `Tool Mix (R/E/B)`, displaying `-` for rows where `has_context_metrics` or `has_tool_mix_metrics` is `False` (clean legacy archive compatibility).
- **Tier 4.1 & 4.4**: append thinking split in Tier 4.1 token cell (`think ...` when `> 0`) and update `_METRIC_FORMULA_ROWS` (never adding `"Lowest CPRT"`, `"Cost ROI"`, or Tier 1 winner-badge literals to Tier 4.4 static copy).

### 3.4 Module & CLI Interface Contracts

- **CLI Flags & Exit Codes (`src/swe_ai_bench/cli.py`)**:
  - `swe-ai-bench run`: add `--isolate-global-config` (`action="store_true"`, `default=False`).
  - `swe-ai-bench report`: add:
    - `--rescore` (`action="store_true"`, `default=False`)
    - `--pricing <path>` (`type=Path`, `default=None`, validated via `_load_pricing_file()`)
    - `--estimate-unmeasured-cache-writes` (`action="store_true"`, `default=False`; implies `--rescore`)
    - `--cache-write-ttl {5m,1h}` (`choices=("5m", "1h")`, `default="5m"`)
  - Fail fast with **exit code `2`** before touching files when:
    - `--rescore` (or `--estimate-unmeasured-cache-writes`) resolves `(output_dir / "results.jsonl").resolve() == input_path.resolve()`;
    - `--pricing` is passed to `report` without `--rescore` (or `--estimate-unmeasured-cache-writes`);
    - `--pricing` is missing, unreadable, malformed, or violates `_validate_pricing_object()` (allowed keys: `input`, `output`, `cache_read`, `cache_write`, `cache_write_1h`).
- **Global Environment Isolation Contract (`sandbox.py`, `adapters.py`, `runner.py`)**:
  - `sandbox.WorktreeSandbox(..., isolate_global_config: bool = False)` creates an ephemeral `0o700` `<parent_tmp>/isolated_global` tree in `__enter__()` (deleted in `__exit__()`) and exposes read-only properties `isolated_home`, `isolated_brain_dir` (`isolated_home/.gemini/antigravity-cli/brain`), `isolated_codex_home`, and `empty_mcp_config_path` (`{"mcpServers":{}}`).
  - **Allowlisted auth copies (check non-symlink ancestors from source config root downward, `0o600` regular-file copy)**:
    - For `agy`: copy ONLY `.gemini/google_accounts.json`, `.gemini/jetski-standalone-oauth-token`, `.gemini/installation_id`, `.gemini/antigravity-cli/installation_id`, `.gemini/antigravity-cli/jetski_state.pbtxt` (when present and non-symlinked from real `Path.home()`); never copy skills, rules, plugins, hooks, `mcp_config.json`, or `GEMINI.md`. On macOS (`darwin`), symlink `isolated_home/Library/Keychains` to non-symlink `real_home/Library/Keychains` so `Security.framework` can read OAuth credentials, and explicitly unlink that symlink in `__exit__()` prior to `shutil.rmtree()`.
    - For `codex`: resolve source `$CODEX_HOME` (if set and non-empty, else `Path.home() / ".codex"`), copy `auth.json` (when non-symlinked from source codex home downward), and write minimal `config.toml` (`mcp_servers = {}`).
  - `WorktreeSandbox.agent_env(self, base_env: dict[str, str] | None = None, *, tool: str = "") -> dict[str, str]`:
    - When `self.isolate_global_config` is `True`: for `"antigravity"` / `"agy"`, sets `HOME`, `XDG_CONFIG_HOME`, and `ANTIGRAVITY_BRAIN_DIR` (`isolated_brain_dir`), while preserving unset language toolchain cache env vars (`GOPATH`, `GOMODCACHE`, `GOCACHE`, `CARGO_HOME`, `RUSTUP_HOME`) pointing to non-symlink host cache directories under `real_home`; for `"codex"` / `"codex-cli"`, sets `CODEX_HOME` (`isolated_codex_home`); for `"claude-code"` / `"claude"`, keeps real `HOME` untouched; for custom tools, sets `XDG_CONFIG_HOME` and `SWE_AI_BENCH_ISOLATED_HOME` without overriding `HOME`.
  - `adapters.BaseToolAdapter.build_command_and_env(self, prompt: str, model: str, extra_env: dict[str, str] | None = None, *, isolate_global_config: bool = False, sandbox_isolation: str = "hooks", mcp_config_path: Path | None = None)` and `BaseToolAdapter.execute(..., isolate_global_config: bool = False, sandbox_isolation: str = "hooks", mcp_config_path: Path | None = None)`:
    - `execute()` reads `env.get("ANTIGRAVITY_BRAIN_DIR")` (for `agy`), `env.get("CODEX_HOME")` (for `codex`), and `env.get("CLAUDE_CONFIG_DIR")` (for `claude`) from the **child subprocess `env`**, not parent `os.environ`.
    - Under `isolate_global_config=True`: `AntigravityAdapter` appends `"--disable-slash-commands"`; `ClaudeCodeAdapter` appends `"--disable-slash-commands"`, `"--setting-sources"` (`""` if `sandbox_isolation == "full"`, `"project"` if `"hooks"`, `"project,local"` if `"none"`), `"--strict-mcp-config"`, and `["--mcp-config", str(mcp_config_path)]` when `mcp_config_path is not None`.
- **Python Module Signatures & Persistence Contracts**:
  - `telemetry.resolve_model_pricing(model, pricing_override=None, custom_pricing_catalog=None) -> tuple[float, float, float, float, str]` (preserved 5-tuple).
  - `telemetry.resolve_model_cache_write_1h_rate(model, pricing_override=None, custom_pricing_catalog=None) -> float`.
  - `telemetry.estimate_cost_usd(model, prompt_tokens, completion_tokens, *, cache_read_tokens=0, cache_creation_tokens=0, cache_creation_1h_tokens=0, uncached_input_tokens=None, pricing_override=None, custom_pricing_catalog=None) -> float`.
  - `telemetry.parse_agent_telemetry(..., tool: str = "", allow_host_transcript_lookup: bool = True, estimate_unmeasured_cache_writes: bool = False, cache_write_ttl: str = "5m") -> dict[str, Any]`.
  - `runner.HARNESS_SCHEMA_VERSION = "2026-12-12.v1.6"` and `_compute_run_content_hash()` includes `"isolate_global_config"` and `"cache_write_1h_rate"`.
  - `runner.BenchmarkOrchestrator(..., isolate_global_config: bool = False)`: suppresses `[Warning] Active user-global hooks detected` when `isolate_global_config` is `True`; persists `exec_res["transcript_path"]` to `runs/<safe_run_id>/transcript.jsonl` inside the `with WorktreeSandbox(...)` block **before** `__exit__()` deletes `_parent_tmp`; passes that persisted transcript path (if created) to `parse_agent_telemetry(..., tool=entry.tool)` and reads all new `v1.6` telemetry keys via `.get(..., 0/False)` so minimal `_spy_parse` test doubles stay compatible.
  - `report.rescore_records(records: list[BenchmarkRunRecord], archive_root: Path, *, custom_pricing_catalog: dict[str, dict[str, float]] | None = None, estimate_unmeasured_cache_writes: bool = False, cache_write_ttl: str = "5m") -> list[BenchmarkRunRecord]`:
    - Preserves `correctness`, `hygiene`, `wall_clock_seconds`, `timed_out`, and existing `efficiency` fields (`total_turns`, `patch_application_failures`, `files_inspected`, `files_edited`, `file_relevance_precision`, `error_self_correction_ratio`, `hook_denials`). Skips re-parse for `telemetry_source == "missing"` or `failure_reason == "cli_missing"`.
    - Validates `meta.artifact_dir` and each individual log file (`stdout.log`, `stderr.log`, `transcript.jsonl`) with `not os.path.islink()` + `.resolve().relative_to(archive_root.resolve())`, calling `parse_agent_telemetry(..., allow_host_transcript_lookup=False)` when `stdout.log` exists (updating `efficiency.tool_calls_*` and `economics.*`), or standalone token re-pricing when absent. Respects `--pricing` override over prior `"provider"` costs (`cost_source = "custom_pricing"`) while keeping `"provider"` unchanged when `--pricing` is omitted.

#### Legacy Test Contract Migration Note (Expected Updates in Stage 2b / Stage 3)
Because this specification is **Contract-changing** (`Intent §1`), downstream plan/build steps intentionally update these four existing unit test expectations:
1. `tests/test_models_and_telemetry.py` (`test_verified_model_pricing_catalog_keys_and_precedence`): add `"gpt-5.3-codex"` and `"gpt-5.2-codex"` (`33` keys total) while keeping `MODEL_PRICING_PER_1M` 2-tuple assertions intact.
2. `tests/test_runner_and_report.py` (`test_adapter_command_construction`): update `ClaudeCodeAdapter.build_command_and_env` expected flags from `["--output-format", "json"]` to `["--output-format", "stream-json", "--verbose"]`.
3. `tests/test_matrix_hardening.py` (line ~521–522): update hardcoded `opus-5.5-high` cache-read expectation from `$0.40/M` (`0.086`) to `$0.20/M` (`0.068`).
4. `tests/test_matrix_hardening.py` (line ~2468): update asserted `HARNESS_SCHEMA_VERSION` from `"2026-12-11.a2"` to `"2026-12-12.v1.6"`.

---

## 4. Alternatives Considered & Trade-Offs

1. **Retain vendor-prefix cache-read multipliers with version-regex exceptions instead of explicit 4-rate USD tuples**:
   - Rejected by author: pricing tiers change non-uniformly by model slug (`claude-opus-5-5` is 5%, `claude-opus-4-6` is 10%, `gpt-4.1` is 25%, `gpt-5.2-pro` omits cache discounts), so prefix heuristics silently misprice future releases. Explicit `(input, output, cache_read, cache_write)` tuples in `MODEL_FULL_PRICING_PER_1M` keep rate tables auditable in one place while derived `MODEL_PRICING_PER_1M` preserves import compatibility.
2. **Add `"hermetic"` as a fourth `--sandbox-isolation` value (or enable global config isolation by default)**:
   - Rejected by author: `--sandbox-isolation` (`hooks | full | none`) governs repository-local control files (for example, keeping repo `AGENTS.md` active under `"hooks"` while isolating user-global plugins), and defaulting global isolation to `True` would break zero-config authentication in headless environments that depend on keychain/plugin helpers unless operators opt in. Keeping `--isolate-global-config` as an orthogonal opt-in boolean allows clean parity testing in all matrix combinations without altering existing `"hooks"` / `"full"` workflows.
3. **Keep `ClaudeCodeAdapter` on `--output-format json` with post-hoc `~/.claude/projects/` scraping instead of `--output-format stream-json --verbose`**:
   - Rejected by author: `--output-format json` flushes nothing to stdout on SIGTERM timeout and completely omits read-only `Read`/`Glob`/`Grep` tool calls from summary JSON. Switching to `stream-json --verbose` with `message.id` deduplication and final-`result` precedence delivers real-time streaming steps, timeout telemetry recovery directly on stdout, and exact read/edit/bash tool tracking in both normal and killed runs, reserving session JSONL lookup purely as a backup when stdout is empty.
4. **Bake unmeasured `Δcache_read` Anthropic cache-write estimates into primary `estimated_cost_usd` (or count timeout-with-passing-tests as `pass_at_1 = True`)**:
   - Rejected by author: both choices compromise primary benchmark integrity. Turning lower-bound `Δcache_read` approximations into default primary costs fabricates unmeasured tokens, while counting timed-out runs as passing violates strict wall-clock contracts. Disclosing `cache_write_unmeasured` + `(+K verified on timeout)` diagnostically and providing opt-in `report --estimate-unmeasured-cache-writes` keeps primary numbers strictly factual while exposing the exact economic and correctness sensitivities.

---

## 5. Risks, Failure Modes & Mitigations

| Risk / Failure Mode | Impact | Mitigation |
| :--- | :--- | :--- |
| Missing or Keychain-stored auth under `--isolate-global-config` prevents `agy` / `claude` / `codex` login | Runs fail with tool auth error (`tool_error`) | Keep `HOME` untouched for `claude` (use `--setting-sources` + `--strict-mcp-config`), copy allowlisted non-symlink auth files with `0600` permissions for `agy` and `codex`, symlink macOS `Library/Keychains` into `isolated_home/Library` (unlinked before `shutil.rmtree` on exit) while preserving non-symlink host toolchain caches (`GOPATH`/`GOMODCACHE`/`GOCACHE`/`CARGO_HOME`/`RUSTUP_HOME`) for `agy`, and document prerequisite file-based login for isolated Codex/Agy runs |
| Claude `stream-json` double-counting incremental `assistant` chunks with final `result` usage | 2x+ inflated prompt, cache, and completion tokens | Deduplicate `assistant` events by `message.id` (keep last snapshot), and when `type == "result"` carries `usage` or `modelUsage`, discard `assistant` token sums in favor of `result` |
| Ambiguous `thinking_tokens` schema in future third-party adapters omitting `total_tokens` | Thinking tokens either double-counted or dropped | Apply deterministic 3-tier priority (`total_tokens` arithmetic first, OpenAI reasoning sub-keys second, `raw_out >= thinking` guarded adapter identity third) with unit tests on every branch |
| Path traversal or symlink escape in `artifact_dir` during `--rescore` or auth file copies during global isolation | Arbitrary file read outside archive directory or leakage of real host files | Canonicalize paths via `.resolve()`, enforce `relative_to(archive_root)` and `not os.path.islink()` on `artifact_dir` and each archive log file, check `not os.path.islink()` from source config root downward on allowlisted auth files (safe under macOS `/var -> private/var` temp paths), and skip unsafe entries cleanly |
| Accidental mutation of original `bench-results/*/results.jsonl` during `--rescore` | Corrupts historical primary benchmark evidence | Require a distinct output target (`(output_dir / "results.jsonl").resolve() != input_path.resolve()`), exiting with code `2` before any write when paths collide |
| Codex `turn.completed` or rollout schema drift across CLI upgrades | Incorrect multi-turn sums or missed timeout telemetry | Guard multi-turn `turn.completed` sums against monotonic cumulative snapshots (`openai/codex#17539`), parse rollout `total_token_usage`/`last_token_usage`, and degrade cleanly to existing regex/`estimated` provenance when schemas are absent |
| Pre-`v1.6.0` `results.jsonl` loading failure or Tier 2 report clutter on legacy runs | Breaks `swe-ai-bench report` on existing archives | Default every additive dataclass field safely in `BenchmarkRunRecord.from_dict()` and render `-` in new Tier 2.3 columns when legacy archives lack context or tool-mix fields |

---

## 6. Policy, Security & Quality Constraints

Recorded per `.agents/skills/secure-api-design/checklist.md` (`SEC-01`–`SEC-24`):

- **SEC-01**: `N/A (local offline benchmark CLI and static report generator; no network server routes or inbound authentication flows)`
- **SEC-02**: `N/A (single-user CLI operating on explicit local workspace/archive paths)`
- **SEC-03**: **pass** (all CLI inputs `--pricing`, `--matrix`, and parsed logs expose/persist only explicitly allowlisted schema fields; `BenchmarkRunRecord` serializes deterministic fields only)
- **SEC-04**: `N/A (no server roles/RBAC endpoints)`
- **SEC-05**: `N/A (no multi-tenant backend database)`
- **SEC-06**: `N/A (CLI reads local auth files read-only; no token parsing in URLs)`
- **SEC-07**: **pass** (`_load_pricing_file()` and `_validate_pricing_object()` enforce strict allowlisted keys `{input, output, cache_read, cache_write, cache_write_1h}` and reject unknown fields with exit `2`)
- **SEC-08**: **pass** (numeric bounds enforce finite non-negative pricing values, bounded CLI flags `--timeout` `1..86400`, `--repeats` `1..100`, `--concurrency` `1..64`, and non-empty 1..128-char model keys)
- **SEC-09**: **pass** (all CLI adapters invoke subprocesses via `argv` lists with `shell=False`; zero `eval`, `exec`, or interpolated shell execution when extracting Codex/Claude command paths)
- **SEC-10**: **pass** (strict path containment for `meta.artifact_dir` under `input_path.parent`, `runs/<safe_run_id>` under `output_dir/runs`, validated `conversation_id`/`session_id`/`thread_id`, and symlink-rejecting allowlisted auth copy inside `0700` ephemeral sandbox dirs)
- **SEC-11**: `N/A (zero outbound HTTP/URL fetching in benchmark runner, telemetry, or report modules)`
- **SEC-12**: **pass** (strictly `json.loads` over UTF-8 text; zero `pickle`, `yaml.load`, or unsafe deserializers)
- **SEC-13**: `N/A (no server endpoints or rate-limited HTTP APIs)`
- **SEC-14**: **pass** (`BaseToolAdapter.execute()` and verification commands enforce explicit `timeout_seconds` with POSIX process-group reaping `_terminate_process_group()` and sandbox teardown in `__exit__`)
- **SEC-15**: `N/A (no signup, checkout, or password-reset flows)`
- **SEC-16**: **pass** (auth credentials for isolated `agy`/`codex` runs come solely from local `$HOME` at runtime into `0600` ephemeral files cleaned up on exit; zero hardcoded secrets or keys in code, fixtures, specs, or `results.jsonl`)
- **SEC-17**: **pass** (ephemeral auth paths/tokens, workstation usernames, and raw error stack traces are never written into `results.jsonl`, `report.md`, or `report.html`; report cells escape HTML/Markdown uniformly)
- **SEC-18**: `N/A (no new PII stored; only aggregate token/cost/trajectory metrics persisted)`
- **SEC-19**: `N/A (offline local CLI telemetry processing; transport security delegated to underlying CLIs)`
- **SEC-20**: `N/A (static local HTML file with zero CORS or cookies)`
- **SEC-21**: **pass** (consistent fail-fast CLI validation returning exit code `2` with concise stderr errors)
- **SEC-22**: `N/A (local single-operator benchmark CLI without multi-user security audit log service)`
- **SEC-23**: **pass** (CLI/schema changes and `HARNESS_SCHEMA_VERSION = "2026-12-12.v1.6"` explicitly specified in §3.3–§3.4)
- **SEC-24**: **pass** (zero new third-party dependencies; strictly Python 3.14+ stdlib and local existing CLIs)

---

## 7. Adversarial Review & Sign-Off

- **Spec Gate Verdict**: [x] PASSED by `adversarial-review` (stateless Goldfish review; Pass 1: 1 Blocker, 4 Important, 4 Nit resolved via `PROPOSE FIX`; Pass 2: `VERDICT: pass`, 0 findings)
- **Sign-off**: [x] Approved by @cc4i on 2026-12-12
- **Ready for Stage 2b (Plan)**: `docs/plans/YYYY-MM-DD-telemetry-accounting-explicit-model-pricing-and-harness-fairness-plan.md`
