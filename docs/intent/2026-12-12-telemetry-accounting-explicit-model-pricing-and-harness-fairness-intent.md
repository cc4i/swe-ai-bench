---
slug: telemetry-accounting-explicit-model-pricing-and-harness-fairness
kind: intent
status: accepted
---

# Intent: Telemetry Accounting, Explicit Model Pricing, and Harness Fairness

**Author**: @cc4i (with Product Analyst)  
**Date**: 2026-12-12  
**Target Milestone**: v1.6.0  

---

## 1. Problem Statement
*Describe the pain point or opportunity in plain terms. What cannot be done today? Who is affected?*

**Classification**: **Contract-changing** (modifies built-in pricing schema semantics, provider-specific output-token normalization, cache-write provenance/accounting, global prompt isolation, cross-CLI adapter telemetry parity, and report diagnostic metrics; requires a Stage 2a Spec before planning or code edits).

- **Current State**: Forensic investigation of the `bench-results/kais-v15/` benchmark suite (`5` tasks × `3` configurations under `antigravity` / `agy` `v1.5.29`), paired with cross-CLI schema verification against official Claude Code and OpenAI Codex CLI specifications, uncovered seven compounding telemetry, pricing, and harness-fairness distortions in `swe-ai-bench`:
  1. **Double-counting `thinking_tokens` for inclusive adapters (`agy`)**: In `agy` `v1.5.29` (`ccpa.mapMasterUsageMetadata` and `genaisdk.mapUsageMetadata`), `ModelUsageStats.OutputTokens` already equals `CandidatesTokenCount + ThoughtsTokenCount`, while `ThinkingOutputTokens` copies `ThoughtsTokenCount`. `steps.BuildJSONOutput` emits both `usage.output_tokens` and `usage.thinking_tokens` verbatim and sets `total_tokens = input_tokens + output_tokens`. In `bench-results/kais-v15/`, `agy-gemini-4-neon-high` `TASK-001` emits `input_tokens=154,139`, `output_tokens=28,181`, `thinking_tokens=17,804`, `total_tokens=182,320` (`154,139 + 28,181 = 182,320`). However, `src/swe_ai_bench/telemetry.py` unconditionally computes `output_tokens + thinking_tokens` (`45,985` recorded completion tokens), billing Gemini thinking tokens twice (`+$0.45/run`, `+$0.75/pass` across `kais-v15`), while `agy` emits `thinking_tokens=0` for `opus-5.5-high`. On `TASK-002`, Neon High records `101,569` completion tokens instead of `56,026`, even though all `42` transcript turns contain only `28,539` total visible characters.
  2. **Hardcoded vendor-prefix cache-read ratios (`10%`) instead of explicit per-model dollar rates**: Built-in pricing stores only `(input, output)` 2-tuples and derives `cache_read` via vendor-prefix multipliers (`0.10x` for Claude/Gemini/most GPT, `0.25x` for `gpt-4.1`). Newer model generations cut cache reads to `5%` (`Claude Opus 5.5` `$0.20/M` on `$4.00/M`; `Gemini 4 Neon` `$0.15/M` on `$3.00/M`). Across `90%–96%` cache-hit SWE trajectories, the 2x overcharge adds `+$0.58/run` to Neon High and `+$0.32/run` to Opus High in `kais-v15`.
  3. **Unaccounted Anthropic cache-write surcharge when adapters omit `cache_creation_tokens`**: Inside `agy` `v1.5.29`, `anthropicconverter.Usage.ToTokenUsage` folds `CacheCreationInputTokens` into `PromptTokenCount` before downstream `ccpa.mapMasterUsageMetadata` strips `CachedContentTokenCount`. As a result, `agy` `ModelUsageStats.InputTokens` merges `Anthropic_Input + Anthropic_CacheCreation` and emits `CacheWriteTokens = 0`, leaving `cache_creation_tokens=0` across all `5` `opus-5.5-high` runs in `kais-v15` and billing cache writes at `1.0x` instead of Anthropic's `1.25x` (5-minute TTL) or `2.0x` (1-hour TTL) rate. Across `kais-v15` Opus transcripts, per-turn positive `cache_read_tokens` deltas establish a `115.5k` avg lower bound vs. `139.8k` `input_tokens` upper bound (`$0.116–$0.140/run` extra surcharge at 5m TTL, ~`$0.35/pass`).
  4. **User-global prompt, skill, and MCP context leaking into sandboxed benchmark runs**: `--sandbox-isolation full` strips only repository-local control files (`.agents/`, `.claude/`, `AGENTS.md`, `CLAUDE.md`) while leaving workstation-global skills, plugins, rules, and MCP declarations active. In `kais-v15`, turn-1 initial prompts averaged `41.5k` tokens on Gemini 4 Neon and `66.4k` tokens on Opus 5.5, compounding quadratic multi-turn cache-read volume (`O(turns * context)`) on higher-turn models and skewing cost comparisons against clean-harness benchmarks (such as Artificial Analysis).
  5. **Limited visibility into timeout-with-passing-tests and trajectory token-explosion drivers**: In `kais-v15`, Neon High's `TASK-002` patch passed all `533` tests (`verification_exit_code=0`, `F2P=1/1`) before hitting the `600s` wrap-up timeout (strict Pass@1 `3/5` vs. `4/5` verified patches), and Neon High executed `137` `read_file` calls (`264.6 KB` tool output, `187.6k` peak context) vs. Opus's `11` `read_file` calls (`76.8 KB`, `117.3k` peak context) — operational drivers that currently require manual transcript forensics to diagnose.
  6. **Claude Code (`claude`) adapter telemetry gaps**:
     - `modelUsage` (camelCase: `inputTokens`, `outputTokens`, `cacheReadInputTokens`, `cacheCreationInputTokens`, `costUSD`) is ignored; when subagents or auxiliary models (for example, Haiku side-calls) execute alongside the primary model, `total_cost_usd` covers every model in `modelUsage` while reported token counts reflect only top-level `usage`.
     - `usage.cache_creation.ephemeral_1h_input_tokens` (`2.0x` 1-hour write TTL) vs. `ephemeral_5m_input_tokens` (`1.25x` 5-minute write TTL) is unparsed when `--pricing` overrides `total_cost_usd`.
     - `--output-format json` emits nothing until clean exit, leaving timed-out runs with empty stdout and heuristic `estimated` fallback (no `~/.claude/projects/.../<session_id>.jsonl` session-log fallback; switching to `--output-format stream-json --verbose` without deduplication risks 2x double-counting per-step `usage` plus the final cumulative `result`).
     - The single summary JSON omits tool-call read paths, collapsing `files_inspected` to `len(edited_files)` and inflating `file_relevance_precision` toward `1.00` compared to `agy`.
  7. **OpenAI Codex CLI (`codex`) adapter telemetry & pricing gaps**:
     - `codex exec --json` emits one `turn.completed` event wrapping all internal tool steps, collapsing `total_turns` to `1` per prompt instead of counting actual model/tool steps.
     - Timed-out runs emit zero `turn.completed` events and lack a fallback parser for `~/.codex/sessions/.../rollout-*.jsonl` (`token_count` -> `total_token_usage` / `last_token_usage` and `reasoning_output_tokens`), dropping telemetry to `estimated`.
     - Nested `item.completed` events (`file_change.changes[].path`, `command_execution`) are missed by top-level path scanning, inflating `file_relevance_precision`.
     - Newer `codex-rs` `cache_write_input_tokens` is unmapped (and mixing non-zero cache writes with subset `cached_input_tokens` hits the disjoint branch incorrectly); multi-turn cumulative `turn.completed` events (`openai/codex#17539`) risk overcounting if naively summed.
     - Built-in pricing lacks explicit Codex-family model slugs (for example, `gpt-5.3-codex`, `gpt-5.2-codex`) even though Codex `--json` emits no `total_cost_usd`.

- **User Pain / Friction**:
  1. **Reversed economic conclusions**: Inflated output/thinking and cache-read billing makes higher-accuracy Gemini runs appear more expensive per pass (`$4.90` CPRT reported vs. `$3.18` / `$2.38` corrected) than Opus (`$3.58` reported vs. `$3.13` corrected).
  2. **Stale pricing model**: Prefix-based ratios break whenever providers change cache discounts across model generations.
  3. **Uncontrolled harness overhead**: Global workstation customizations inject tens of thousands of tokens per turn into benchmark runs, obscuring true model-vs-model efficiency.
  4. **Blind failure diagnosis**: Reports hide when a timed-out run actually produced a test-passing patch or why one model consumed 2x–3x more cached tokens.
  5. **Cross-tool telemetry asymmetry**: Comparing `agy`, `claude`, and `codex` produces apples-to-oranges turn counts, `file_relevance_precision`, timeout telemetry recovery, and multi-model token vs. cost totals.

- **Impact & Urgency**: High. Together, issues 1–3 inflate Neon High's reported `kais-v15` cost from `$1.91/run` to `$2.94/run` (`+54%`) and distort CPRT from `$3.18/pass` (`$2.38/pass` counting `TASK-002`'s verified patch) to `$4.90/pass`, reversing economic rankings against Opus 5.5 High (`$1.25/run`, `$3.13/pass` corrected vs. `$1.43/run`, `$3.58/pass` reported), while issues 6–7 prevent fair multi-harness comparisons across `agy`, `claude`, and `codex`.

---

## 2. Proposed Outcome
*What does success look like when this is completed?*

- **Adapter-accurate output and thinking-token normalization**: `swe-ai-bench` never double-counts `thinking_tokens` for inclusive adapters (such as `agy`), preserves accuracy for disjoint-thinking providers, and separates visible vs. thinking output tokens cleanly for diagnostic reporting.
- **Explicit 4-rate per-model USD pricing**: All built-in models (including explicit Codex-family slugs) carry explicit `(input, output, cache_read, cache_write)` USD rates per 1M tokens aligned with current first-party rate cards, support Anthropic 5-minute (`1.25x`) vs. 1-hour (`2.0x`) cache-write TTLs, and restrict ratio multipliers strictly to partial user-supplied overrides that omit cache rates.
- **Transparent cache-write accounting & provenance**: Capture `cache_creation_tokens` wherever exposed by native CLI output or transcripts, and explicitly disclose/flag unmeasured cache-write surcharges when an adapter omits them for surcharge-bearing providers.
- **Cross-CLI adapter telemetry parity (`agy`, `claude`, `codex`)**:
  - **Claude Code (`claude`)**: Aggregate multi-model / subagent usage from `modelUsage`, parse 5m vs. 1h cache-write TTLs, recover telemetry on timeout, and capture read-file inspections accurately without stream double-counting.
  - **OpenAI Codex CLI (`codex`)**: Count actual internal steps/turns rather than collapsing to `1`, recover timeout telemetry from session rollout logs, extract nested `item.*` file paths, handle `cache_write_input_tokens` and cumulative `turn.completed` events safely without double-counting subset `cached_input_tokens`, and surface `reasoning_output_tokens` cleanly without double-counting `output_tokens`.
- **Clean user-environment isolation option**: Provide an opt-in or configurable clean-home/global-config isolation mode so workstation-global skills, rules, plugins, and MCP definitions do not inflate turn-1 prompt size (`41k–66k` tokens) or skew multi-turn economics without touching the user's real config directories.
- **Diagnostic report clarity**: Surface verified-patch-on-timeout counts alongside strict `Pass@1` (while keeping strict timeout failure semantics intact) and report high-level trajectory drivers (separated thinking tokens, turn-1 vs. peak context size, and tool-call category mix).
- **Archive compatibility**: Document exact compatibility boundaries or support re-scoring existing `results.jsonl` and `runs/*/stdout.log` archives cleanly under corrected normalization and pricing.

---

## 3. Affected Users & Systems
*Who interacts with this change and which systems are touched?*

- **Target Personas / Users**: Benchmark operators, AI/SWE platform engineers, and engineering leaders comparing coding models and agent harnesses.
- **Affected Systems / Services**:
  - Telemetry parsing, token normalization, and cost estimation
  - Built-in model pricing catalog and CLI `--pricing` override validation
  - Sandbox and CLI adapter environment isolation (`agy`, `claude`, `codex`)
  - Benchmark runner orchestration and report aggregation/rendering (`report.md`, `report.html`)
  - Unit/regression tests and user documentation (`README.md`, `docs/FEATURE-MAP.md`)
- **Third-Party Dependencies**: None beyond Python 3.14+ standard library and existing local CLI harnesses (`agy`, `claude`, `codex`).

---

## 4. Constraints & Boundaries
*What must NOT change? What constraints must be respected?*

- **Security & Privacy**: Zero workstation-specific paths, credentials, or PII in committed docs, `results.jsonl`, or generated reports; global environment isolation must never modify, delete, or corrupt the operator's real home/config directories (`~/.gemini`, `~/.claude`, `~/.codex`).
- **Performance**: Negligible overhead during telemetry parsing, cost lookup, and report rendering.
- **Backward Compatibility**:
  - Existing `results.jsonl` datasets must remain loadable without breaking report generation.
  - Existing public pricing constants/overrides (`MODEL_PRICING_PER_1M` imports and `--pricing` JSON input/output overrides) must remain backward-compatible.
  - Strict `pass_at_1 = False` semantics on agent or verification timeouts must remain intact (never relax timeout gating).
- **Out of Scope**:
  - Modifying upstream CLI binaries (`agy`, `claude`, `codex`) or provider APIs.
  - Live network price scraping or external pricing API dependencies.
  - Changing Artificial Analysis benchmark methodology or adding non-SWE benchmark suites.
  - Hosting external web dashboards or BI servers.

---

## 5. Open Questions & Assumptions
*What unknowns need resolution before or during technical design?*

1. **Inclusive vs. disjoint `thinking_tokens` detection rule**: Should `swe-ai-bench` determine whether `output_tokens` already includes `thinking_tokens` by adapter identity (e.g., `agy` inclusive), by payload arithmetic (`input_tokens + output_tokens == total_tokens` when `total_tokens` is present), or a combination of both?
2. **Anthropic cache-write handling when `cache_creation_tokens` is omitted by `agy`**: Should missing `cache_creation_tokens` remain `$0` with an explicit report provenance warning (`cache_write_unmeasured`), or also offer an opt-in estimator using the per-turn positive `cache_read_tokens` delta lower bound (`sum(max(0, Δcache_read))`) alongside 5m vs. 1h TTL assumptions?
3. **Global environment isolation UX & default**: Should stripping user-global skills, rules, plugins, and MCP config be modeled as a new `--sandbox-isolation` level (e.g., `hermetic` / `clean-home`) or a separate flag (e.g., `--isolate-global-config`), and should it be opt-in or default for `run`?
4. **Retroactive re-scoring of existing `bench-results/*/results.jsonl`**: Should `swe-ai-bench report` (or a dedicated re-score command/flag) recompute tokens and costs from saved `runs/*/stdout.log` artifacts using updated pricing and fixed thinking-token normalization, or apply only to new runs?
5. **Timeout-with-passing-tests & trajectory diagnostics scope**: Which trajectory diagnostics (separated `thinking_tokens`, turn-1 vs. peak context size, tool-call read/edit/bash counts, verified-patch-on-timeout summary) belong in this `v1.6.0` specification versus a separate follow-up intent?
6. **Claude Code and Codex streaming vs. session-log fallback strategy**: Should `ClaudeCodeAdapter` switch to `--output-format stream-json --verbose` (with deduplicated final-`result` accounting and real tool-read extraction) or retain `--output-format json` plus `~/.claude/projects/` session-log fallback, and should `CodexAdapter` read `~/.codex/sessions/` rollouts on timeout?

---

## 6. Approval & Handover
- **Product Owner Review**: [x] Approved by @cc4i on 2026-12-12
- **Ready for Stage 2a (Spec)**: `docs/specs/2026-12-12-telemetry-accounting-explicit-model-pricing-and-harness-fairness-design.md`
