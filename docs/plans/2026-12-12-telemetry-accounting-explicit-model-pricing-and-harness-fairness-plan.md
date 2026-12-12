---
slug: telemetry-accounting-explicit-model-pricing-and-harness-fairness
kind: plan
status: shipped
shipped: dcb7fd3
approved_by: @cc4i
approved_on: 2026-12-12
approval_ref: "chat:@cc4i approve+finish-the-intent"
parent: docs/specs/2026-12-12-telemetry-accounting-explicit-model-pricing-and-harness-fairness-design.md
---

# Plan: Telemetry Accounting, Explicit Model Pricing, and Harness Fairness

**Linked Spec**: [`2026-12-12-telemetry-accounting-explicit-model-pricing-and-harness-fairness-design.md`](../specs/2026-12-12-telemetry-accounting-explicit-model-pricing-and-harness-fairness-design.md)  
**Author**: `@cc4i` (with Planner)  
**Date**: `2026-12-12`

---

## 1. Scope & Strategy

- **Objective**: Implement the `v1.6.0` telemetry, pricing, harness-fairness, archive re-scoring, and diagnostic reporting contracts across `src/swe_ai_bench/{models,telemetry,sandbox,adapters,runner,cli,report}.py` without breaking legacy `results.jsonl` archives or relaxing strict `pass_at_1 = False` timeout semantics.
- **Strategy**: Strict behavioral Test-Driven Development (`Red -> Green -> Refactor/Verify`, ending every build group with `make verify`) across 4 sequential build/documentation groups, followed by Group 5 (archive re-scoring + live `kais-v15` isolated benchmark re-run) and Group 6 (`Ship`, Stage 5 `pr-review` only).
- **Estimated Execution Groups**: 3 TDD build groups + Group 4 (Documentation & Evals) + Group 5 (Archive Re-Scoring & Live Benchmark Re-Run) + Group 6 (`Ship`).

### Affected Callers & Blast Radius

Verified via direct `grep` and file inspection across `src/swe_ai_bench/` and `tests/`:

- `src/swe_ai_bench/models.py`: `RunMeta`, `EfficiencyMetrics`, `EconomicsMetrics`, `BenchmarkRunRecord.from_dict()` (called by `runner.py`, `report.py`, and all test suites). Adding optional defaulted fields keeps existing construction and legacy `results.jsonl` loading intact.
- `src/swe_ai_bench/telemetry.py`:
  - `MODEL_PRICING_PER_1M`: imported by `tests/test_models_and_telemetry.py` (`test_verified_model_pricing_catalog_keys_and_precedence`) and external callers. Derived from `MODEL_FULL_PRICING_PER_1M` so 2-tuple contract remains intact; `tests/test_models_and_telemetry.py` updates expected key count from `31` to `33` (`gpt-5.3-codex`, `gpt-5.2-codex`).
  - `resolve_model_pricing()`, `estimate_cost_usd()`, `parse_agent_telemetry()`: called by `runner.py` and tests (`test_models_and_telemetry.py`, `test_runner_and_report.py`, `test_matrix_hardening.py`). New parameters carry safe defaults (`cache_creation_1h_tokens=0`, `tool=""`, `allow_host_transcript_lookup=True`, `estimate_unmeasured_cache_writes=False`, `cache_write_ttl="5m"`).
  - `tests/test_matrix_hardening.py` line ~521–522: explicit migration of `opus-5.5-high` `cache_read` assertion from `$0.40/M` (`0.086`) to `$0.20/M` (`0.068`).
- `src/swe_ai_bench/sandbox.py`:
  - `WorktreeSandbox` is instantiated by `runner.py` (lines 273, 432), `miner.py` (line 2647), `tests/test_sandbox_and_miner.py`, `tests/test_miner_representative.py`, and `tests/test_matrix_hardening.py`. Default `isolate_global_config: bool = False` and `agent_env(..., *, tool: str = "")` preserve all existing callers.
- `src/swe_ai_bench/adapters.py`:
  - `BaseToolAdapter.build_command_and_env` and `execute` are called by `runner.py` (line 439), `refiner.py` (line 2239), `tests/test_runner_and_report.py`, `tests/test_matrix_hardening.py`, and mocked via `_RecordingFakeAdapter` in `tests/test_prompt_refiner.py` (line 976). Default kwargs (`isolate_global_config=False`, `sandbox_isolation="hooks"`, `mcp_config_path=None`) keep `refiner.py` and existing mocks unbroken; `execute()` forwards isolation kwargs to `build_command_and_env()` only when `isolate_global_config` is `True` or `mcp_config_path is not None`.
  - `tests/test_runner_and_report.py` (`test_adapter_command_construction`): explicit migration of `ClaudeCodeAdapter` expected output flags from `["--output-format", "json"]` to `["--output-format", "stream-json", "--verbose"]`.
- `src/swe_ai_bench/runner.py`:
  - `HARNESS_SCHEMA_VERSION` updates from `"2026-12-11.a2"` to `"2026-12-12.v1.6"` (`tests/test_matrix_hardening.py` line ~2468 updated accordingly).
  - `tests/test_runner_and_report.py` (`_spy_parse`, line 608) returns a minimal telemetry dict; `evaluate_single_run()` reads all additive `v1.6` keys using `.get(..., 0/False)`.
  - `tests/test_prompt_quality.py` (line 1060) patches `swe_ai_bench.runner.WorktreeSandbox`; `evaluate_single_run()` guards optional `empty_mcp_config_path` access on mocked sandboxes cleanly.
- `src/swe_ai_bench/cli.py` and `src/swe_ai_bench/report.py`:
  - `generate_reports()` signature remains unchanged; new `rescore_records()` and `report --rescore` / `--pricing` / `--estimate-unmeasured-cache-writes` / `--cache-write-ttl` add strictly opt-in behavior.
  - Tier 1 8-column layout, Angle 1/2 weights, `cprt_eligible`/`tok_eligible`, and Pareto rules stay unchanged so all existing `test_report_progressive_disclosure.py` and `test_matrix_hardening.py` Tier 1/Tier 4 invariants remain green.

### Zero-Decision Technical Pins

Every symbol, schema, signature, flag, constant, and migration is settled below with zero open choices:

1. **Data Models (`src/swe_ai_bench/models.py`)**:
   - `RunMeta`: add `isolate_global_config: bool = False`.
   - `EfficiencyMetrics`: add `tool_calls_read: int = 0`, `tool_calls_edit: int = 0`, `tool_calls_bash: int = 0`, `tool_calls_other: int = 0`.
   - `EconomicsMetrics`: add `thinking_tokens: int = 0`, `cache_creation_1h_tokens: int = 0`, `turn1_prompt_tokens: int = 0`, `peak_prompt_tokens: int = 0`, `cache_write_unmeasured: bool = False`, `estimated_cache_write_tokens: int = 0`.
   - `BenchmarkRunRecord.from_dict()`: `_filter_dataclass_kwargs` filters fields safely; legacy records lacking any of the above fields load with deterministic defaults (`False` / `0`).

2. **Explicit 4-Rate Pricing & Token Normalization (`src/swe_ai_bench/telemetry.py`)**:
   - `MODEL_FULL_PRICING_PER_1M: dict[str, tuple[float, float, float, float]]` defines the exact `33` keys `(input, output, cache_read, cache_write)` from Spec §3.3.A (including `gpt-5.3-codex: (1.75, 14.00, 0.175, 1.75)` immediately after `gpt-5.4` and `gpt-5.2-codex: (1.75, 14.00, 0.175, 1.75)` immediately after `gpt-5.2-pro`).
   - `MODEL_PRICING_PER_1M = {k: (v[0], v[1]) for k, v in MODEL_FULL_PRICING_PER_1M.items()}`.
   - `_is_anthropic_model(model_key: str) -> bool`: checks `strip().lower()` and `normalize_canonical_model(model_key)` against prefixes `("claude", "opus", "sonnet", "haiku")`.
   - `MODEL_CACHE_WRITE_1H_PRICING_PER_1M: dict[str, float]`: maps each key in `MODEL_FULL_PRICING_PER_1M` to `round(v[0] * 2.0, 6)` when `_is_anthropic_model(k)` else `v[3]`.
   - `resolve_model_pricing(model, pricing_override=None, custom_pricing_catalog=None) -> tuple[float, float, float, float, str]`: resolves custom override -> custom catalog -> `MODEL_FULL_PRICING_PER_1M` (with `"default"` fallback). `_default_cache_multipliers()` is used **only** inside `_expand_pricing_dict()` for partial user `--pricing` overrides.
   - `resolve_model_cache_write_1h_rate(model, pricing_override=None, custom_pricing_catalog=None) -> float`: returns `float(entry["cache_write_1h"])` when supplied in override/catalog, else `round(in_rate * 2.0, 6)` if `_is_anthropic_model(key)` else `cw_rate` for custom entries; for built-ins looks up `MODEL_CACHE_WRITE_1H_PRICING_PER_1M[key_used]`.
   - `estimate_cost_usd(model, prompt_tokens, completion_tokens, *, cache_read_tokens=0, cache_creation_tokens=0, cache_creation_1h_tokens=0, uncached_input_tokens=None, pricing_override=None, custom_pricing_catalog=None) -> float`: clamps `c1h = min(c_create, max(0, cache_creation_1h_tokens))`, `c5m = max(0, c_create - c1h)`, bills `c5m` at `cw_rate` and `c1h` at `resolve_model_cache_write_1h_rate(...)`.
   - `_extract_usage_from_mapping(src: dict[str, Any], *, tool: str = "") -> tuple[int, int, int, int, int, int, bool]`: returns `(uncached_in, cache_read, cache_create, cache_create_1h, completion_tokens, thinking_tokens, has_usage)` implementing Spec §3.3.B.1 (Priority 1 `total_tokens` arithmetic -> Priority 2 OpenAI `reasoning_output_tokens` / `output_tokens_details.reasoning_tokens` / `completion_tokens_details.reasoning_tokens` -> Priority 3 guarded adapter identity for `tool.lower().strip() in ("antigravity", "agy", "codex", "codex-cli")` when `base_out >= explicit_think`, else disjoint) and Spec §3.3.B.2 (`ephemeral_1h_input_tokens` / `ephemeral_5m_input_tokens`, independent `disjoint_read` vs `subset_read`, `max(0, raw_in - c_read - disjoint_create)` when `subset_read > 0 or tool_norm in ("codex", "codex-cli")`).
   - `parse_agent_telemetry(..., tool: str = "", allow_host_transcript_lookup: bool = True, estimate_unmeasured_cache_writes: bool = False, cache_write_ttl: str = "5m") -> dict[str, Any]`:
     - Implements Claude `stream-json --verbose` (`assistant` deduplication by `message.id` retaining last snapshot, final `result` precedence without double-counting, `result.modelUsage` multi-model sum + per-model custom pricing, `session_id` `_is_safe_conversation_id` backup lookup under `CLAUDE_CONFIG_DIR/projects` or `~/.claude/projects`, `tool_use` path and tool-call extraction).
     - Implements Codex cumulative `turn.completed` guard (collapse monotonically non-decreasing consecutive snapshots to `[-1]`), rollout `token_count.info.total_token_usage` / `last_token_usage`, `total_turns = max(turn_completed_count, codex_action_item_turns, rollout_api_turns)`, and recursive `item.completed` path extraction (`file_change`, `mcp_tool_call`, `command_execution` token scanner without shell execution).
     - Implements canonical `tool_calls_{read,edit,bash,other}` mapping per Spec §3.3.B.4 across Antigravity, Claude Code, and Codex.
     - Implements `turn1_prompt_tokens`, `peak_prompt_tokens`, `estimated_cache_write_tokens`, `cache_write_unmeasured` (`Spec §3.3.B.5`), and opt-in `estimate_unmeasured_cache_writes` shift + `"+cache_write_est"` suffix.
     - Exposes helper `reprice_telemetry_totals(...)` (shared by `parse_agent_telemetry` and `report.rescore_records`) so standalone `results.jsonl` re-scoring shares one pricing/sensitivity code path with zero duplicated logic.

3. **Global Environment Isolation & Adapter Discovery (`src/swe_ai_bench/sandbox.py`, `src/swe_ai_bench/adapters.py`)**:
   - `WorktreeSandbox(..., isolate_global_config: bool = False)`:
     - In `__enter__()`, when `isolate_global_config=True`, creates `0o700` `<parent_tmp>/isolated_global` with `isolated_home` (`0o700`), `isolated_brain_dir` (`isolated_home/.gemini/antigravity-cli/brain`), `isolated_codex_home` (`<parent_tmp>/isolated_global/codex_home`), and `empty_mcp_config_path` (`{"mcpServers":{}}`).
     - `_copy_allowlisted_regular_file(src_root: Path, rel_path: str, dst_root: Path) -> bool`: validates every path component from `src_root` downward with `not os.path.islink(cur)` (preventing symlink escapes while remaining safe on macOS `/var -> private/var` temp paths), skips missing/non-regular files without error, copies bytes, and `os.chmod(dst, 0o600)`.
     - Allowlist for `agy`: `.gemini/google_accounts.json`, `.gemini/jetski-standalone-oauth-token`, `.gemini/installation_id`, `.gemini/antigravity-cli/installation_id`, `.gemini/antigravity-cli/jetski_state.pbtxt`.
     - Allowlist for `codex`: `$CODEX_HOME/auth.json` (fallback `~/.codex/auth.json`), plus generated `config.toml` (`mcp_servers = {}\n`, `0o600`).
     - `WorktreeSandbox.agent_env(self, base_env: dict[str, str] | None = None, *, tool: str = "") -> dict[str, str]`: sets `HOME`, `XDG_CONFIG_HOME`, `ANTIGRAVITY_BRAIN_DIR` for `antigravity`/`agy`; `CODEX_HOME` for `codex`/`codex-cli`; keeps `HOME` untouched for `claude-code`/`claude`; sets `XDG_CONFIG_HOME` + `SWE_AI_BENCH_ISOLATED_HOME` for custom tools.
   - `adapters.py`:
     - `BaseToolAdapter.build_command_and_env(self, prompt, model, extra_env=None, *, isolate_global_config=False, sandbox_isolation="hooks", mcp_config_path=None)` and `execute(..., isolate_global_config=False, sandbox_isolation="hooks", mcp_config_path=None)`.
     - `execute()` reads `env.get("ANTIGRAVITY_BRAIN_DIR")`, `env.get("CLAUDE_CONFIG_DIR")`, and `env.get("CODEX_HOME")` from the child `env` dict.
     - `AntigravityAdapter`: appends `"--disable-slash-commands"` when `isolate_global_config=True`.
     - `ClaudeCodeAdapter`: always uses `["--output-format", "stream-json", "--verbose"]`; when `isolate_global_config=True`, appends `"--disable-slash-commands"`, `"--setting-sources"` (`""` for `"full"`, `"project"` for `"hooks"`, `"project,local"` for `"none"`), `"--strict-mcp-config"`, and `["--mcp-config", str(mcp_config_path)]` if `mcp_config_path is not None`; recovers session JSONL in `$CLAUDE_CONFIG_DIR/projects` (fallback `~/.claude/projects`) when stdout lacks `session_id` or usage.
     - `CodexAdapter`: recovers `$CODEX_HOME/sessions/**/rollout-*.jsonl` (fallback `~/.codex/sessions`) via `thread_id` in stdout or worktree-needle + `mtime >= wall_start - 1.0` protected by `_CLAIMED_TRANSCRIPTS_LOCK`.

4. **Orchestrator, CLI & Rescore/Diagnostics (`src/swe_ai_bench/runner.py`, `cli.py`, `report.py`)**:
   - `runner.py`: `HARNESS_SCHEMA_VERSION = "2026-12-12.v1.6"`; `BenchmarkOrchestrator(..., isolate_global_config: bool = False)`; `_compute_run_content_hash()` adds `"isolate_global_config"` and `"cache_write_1h_rate"`; `evaluate_single_run()` passes `tool=entry.tool` to `sandbox.agent_env()`, forwards isolation args to `adapter.execute()`, copies `exec_res.get("transcript_path")` to `runs/<safe_run_id>/transcript.jsonl` **before** `WorktreeSandbox.__exit__()`, passes persisted `transcript_path` (if created) to `parse_agent_telemetry(..., tool=entry.tool)`, populates all `v1.6` record fields with `.get(..., 0/False)`; `run_all()` suppresses `[Warning] Active user-global hooks detected` when `self.isolate_global_config` is `True`.
   - `cli.py`:
     - `_ALLOWED_PRICING_KEYS = frozenset({"input", "output", "cache_read", "cache_write", "cache_write_1h"})`.
     - `run`: `--isolate-global-config` (`action="store_true"`, `default=False`).
     - `report`: `--rescore`, `--pricing <Path>`, `--estimate-unmeasured-cache-writes` (implies `--rescore`), `--cache-write-ttl {5m,1h}` (`default="5m"`).
     - Fail fast exit `2` when `(output_dir / "results.jsonl").resolve() == input_path.resolve()` under rescore, when `--pricing` is passed without `--rescore` / `--estimate-unmeasured-cache-writes`, or on invalid `--pricing`.
   - `report.py`:
     - `rescore_records(records, archive_root, *, custom_pricing_catalog=None, estimate_unmeasured_cache_writes=False, cache_write_ttl="5m") -> list[BenchmarkRunRecord]`: checks `not os.path.islink()` + `.resolve().relative_to(archive_root.resolve())` on `meta.artifact_dir` and individual log files (`stdout.log`, `stderr.log`, `transcript.jsonl`), skips re-parse when `telemetry_source == "missing"` or `failure_reason == "cli_missing"`, calls `parse_agent_telemetry(..., allow_host_transcript_lookup=False)` when `stdout.log` exists, else re-prices via `reprice_telemetry_totals(...)`.
     - `_aggregate_groups()` adds `verified_patch_on_timeout_runs`, `avg_thinking_tokens`, `avg_turn1_prompt_tokens`, `avg_peak_prompt_tokens`, `has_context_metrics`, `has_tool_mix_metrics`, `avg_tool_reads`, `avg_tool_edits`, `avg_tool_bash`, `cache_write_unmeasured_runs`, `total_estimated_cache_write_tokens`.
     - Tier 2.1 (`(+{K} verified on timeout)`), Tier 2.2 (`(think {t})`, `⚠ CW unmeasured` with bound), Tier 2.3 (`Context (T1 / Peak)`, `Tool Mix (R/E/B)`, `-` for legacy rows), Tier 4.1 (`think ...`), and Tier 4.4 `_METRIC_FORMULA_ROWS` updates in both `report.md` and `report.html` (zero `"Lowest CPRT"`, `"Cost ROI"`, or winner-badge literals in Tier 4.4 static copy).

---

## 2. File Change Map

*Target Scope & File Boundary (`Create | Modify | Delete`) & Zero-Decision Rule: Every path, helper, and test file touched by this initiative is settled below.*

| Path | Change Type | Purpose / Description |
| :--- | :--- | :--- |
| `src/swe_ai_bench/models.py` | Modify | Add `RunMeta.isolate_global_config`, 4 `EfficiencyMetrics` `tool_calls_*` fields, and 6 `EconomicsMetrics` `v1.6` fields with legacy-safe defaults in `BenchmarkRunRecord.from_dict()` |
| `src/swe_ai_bench/telemetry.py` | Modify | Add `MODEL_FULL_PRICING_PER_1M`, `MODEL_CACHE_WRITE_1H_PRICING_PER_1M`, `resolve_model_cache_write_1h_rate()`, `_is_anthropic_model()`, `reprice_telemetry_totals()`; normalize inclusive vs. disjoint `thinking_tokens`; independent `cache_read`/`cache_write` + 5m/1h split; Claude `stream-json` + `modelUsage` + session JSONL parsing; Codex cumulative guard + rollout + path/step parsing; canonical `tool_calls_*`, `turn1`/`peak_prompt_tokens`, and `cache_write_unmeasured` / `estimated_cache_write_tokens` |
| `src/swe_ai_bench/sandbox.py` | Modify | Add `isolate_global_config: bool = False`, ephemeral `0o700` isolated config tree with `0o600` non-symlink allowlisted auth copies for `agy` and `codex`, `empty_mcp_config_path`, and tool-aware `agent_env(..., *, tool="")` |
| `src/swe_ai_bench/adapters.py` | Modify | Update `BaseToolAdapter.build_command_and_env` and `execute` for isolation flags/env; switch `ClaudeCodeAdapter` to `--output-format stream-json --verbose` + session JSONL fallback; add `CodexAdapter` `$CODEX_HOME/sessions/**/rollout-*.jsonl` fallback using child `env` |
| `src/swe_ai_bench/runner.py` | Modify | Bump `HARNESS_SCHEMA_VERSION = "2026-12-12.v1.6"`; add `isolate_global_config` to `BenchmarkOrchestrator` and `_compute_run_content_hash()`; persist `transcript.jsonl` pre-cleanup; forward `tool` and isolation flags; populate `v1.6` record fields safely |
| `src/swe_ai_bench/cli.py` | Modify | Add `cache_write_1h` to `_ALLOWED_PRICING_KEYS`; add `run --isolate-global-config`; add `report --rescore`, `--pricing`, `--estimate-unmeasured-cache-writes`, `--cache-write-ttl` with exit-code `2` fail-fast guards |
| `src/swe_ai_bench/report.py` | Modify | Add `rescore_records()` with path/symlink containment; add `v1.6` diagnostic aggregations in `_aggregate_groups()` and Tier 2.1/2.2/2.3/4.1/4.4 rendering in Markdown and HTML while preserving legacy compatibility |
| `tests/test_models_and_telemetry.py` | Modify | Update `test_verified_model_pricing_catalog_keys_and_precedence` for `33` keys (`gpt-5.3-codex`, `gpt-5.2-codex`) |
| `tests/test_sandbox_and_miner.py` | Modify | Add/update sandbox tests for `isolate_global_config` isolation tree, permissions, symlink skipping, and non-mutation of real home |
| `tests/test_runner_and_report.py` | Modify | Update `ClaudeCodeAdapter` expected command flags to `["--output-format", "stream-json", "--verbose"]` and verify transcript persistence pre-cleanup |
| `tests/test_matrix_hardening.py` | Modify | Update `opus-5.5-high` cache-read cost expectation (`0.086` -> `0.068`) and `HARNESS_SCHEMA_VERSION` (`"2026-12-11.a2"` -> `"2026-12-12.v1.6"`) |
| `tests/test_report_progressive_disclosure.py` | Modify | Add assertions for Tier 2.1 `(+K verified on timeout)`, Tier 2.2 thinking/CW-unmeasured provenance, Tier 2.3 `Context (T1 / Peak)` + `Tool Mix (R/E/B)` with `-` legacy fallback, and Tier 4.1/4.4 updates |
| `tests/test_telemetry_v16.py` | Create | Dedicated TDD suite for Stories 1–5 (`thinking_tokens` 3-tier disambiguation, explicit 4-rate & 1h cache-write billing, partial/invalid `--pricing`, `cache_write_unmeasured` + opt-in sensitivity, Claude `stream-json` dedup/`modelUsage`/timeout recovery, Codex cumulative guard/rollout/path extraction) |
| `tests/test_isolation_adapters_v16.py` | Create | Dedicated TDD suite for Story 6 (`--isolate-global-config` across `agy`/`claude`/`codex`, `0700`/`0600` perms, symlink rejection, missing auth resilience, `content_hash` separation, user-hook warning suppression, `CLI` validation) |
| `tests/test_rescore_and_diagnostics_v16.py` | Create | Dedicated TDD suite for Story 7 (`report --rescore` non-destructive archive re-parse + standalone fallback, overwrite/path-traversal exit `2` / containment guards, `--estimate-unmeasured-cache-writes`, timeout-verified diagnostics) |
| `docs/FEATURE-MAP.md` | Modify | Document `run --isolate-global-config`, `report --rescore`/`--pricing`/`--estimate-unmeasured-cache-writes`/`--cache-write-ttl`, `v1.6.0` pricing/telemetry parity, and Tier 2/4 diagnostics |
| `README.md` | Modify | Update `MODEL_FULL_PRICING_PER_1M` / cache-TTL table, `ClaudeCodeAdapter` (`stream-json`) & `CodexAdapter` notes, `--isolate-global-config`, `--rescore`, and `v1.6.0` report diagnostics |
| `docs/INDEX.md` | Modify | Regenerate via `python3 .sdlc/scripts/generate_docs_index.py` |

*Delete: None.*

---

## 3. Micro-Stepped Execution Groups

### Execution Group 1: `models.py` + `telemetry.py` (TDD)
- [x] **Step 1.1 (Red)**: Update `tests/test_models_and_telemetry.py` (`33` pricing keys including `gpt-5.3-codex` and `gpt-5.2-codex`) and `tests/test_matrix_hardening.py` (line ~521–522 `opus-5.5-high` `cache_read` `$0.20/M` -> `0.068`). Create `tests/test_telemetry_v16.py` covering Stories 1–5 (inclusive vs. disjoint `thinking_tokens` Priorities 1–3 + malformed/negative inputs, `MODEL_FULL_PRICING_PER_1M` + `MODEL_CACHE_WRITE_1H_PRICING_PER_1M` + `5m`/`1h` split + partial `--pricing`, `cache_write_unmeasured` + passive `estimated_cache_write_tokens` + `reprice_telemetry_totals`, Claude `stream-json` `message.id` dedup + `modelUsage` + `ephemeral_1h_input_tokens` + timeout/session JSONL + `tool_use` tracking, Codex `cached_input_tokens` + `cache_write_input_tokens` + cumulative `turn.completed` guard + rollout `total_token_usage`/`last_token_usage` + `item.completed` step/path extraction, and legacy `BenchmarkRunRecord.from_dict()` compatibility). Run `make test` and confirm expected failures.
- [x] **Step 1.2 (Green)**: Implement `RunMeta`, `EfficiencyMetrics`, and `EconomicsMetrics` additive `v1.6` fields in `src/swe_ai_bench/models.py`, and implement `MODEL_FULL_PRICING_PER_1M`, `MODEL_CACHE_WRITE_1H_PRICING_PER_1M`, `resolve_model_pricing()`, `resolve_model_cache_write_1h_rate()`, `estimate_cost_usd()`, `_extract_usage_from_mapping()`, `reprice_telemetry_totals()`, and `parse_agent_telemetry()` updates in `src/swe_ai_bench/telemetry.py`. Run `make test` and confirm all Group 1 tests pass.
- [x] **Step 1.3 (Refactor & Verify)**: Clean up helper decomposition, type annotations, and zero duplicated pricing/cost logic; run `make verify` (must exit 0).

### Execution Group 2: `sandbox.py` + `adapters.py` (TDD)
- [x] **Step 2.1 (Red)**: Extend `tests/test_sandbox_and_miner.py` and update `tests/test_runner_and_report.py` (`ClaudeCodeAdapter` `["--output-format", "stream-json", "--verbose"]`). Create `tests/test_isolation_adapters_v16.py` covering Story 6 and Adapter discovery (`WorktreeSandbox(..., isolate_global_config=True)` `0o700`/`0o600` tree, `agy` & `codex` allowlisted auth copies, symlink rejection, missing auth tolerance, `empty_mcp_config_path`, tool-aware `agent_env()`, `AntigravityAdapter` `--disable-slash-commands`, `ClaudeCodeAdapter` `--setting-sources` across `hooks|full|none` + `--strict-mcp-config` + `--mcp-config` + `$CLAUDE_CONFIG_DIR/projects` empty-stdout timeout recovery, `CodexAdapter` `$CODEX_HOME/sessions/**/rollout-*.jsonl` timeout recovery + `_CLAIMED_TRANSCRIPTS_LOCK`, and zero mutation of real home). Run `make test` and confirm expected failures.
- [x] **Step 2.2 (Green)**: Implement global isolation in `src/swe_ai_bench/sandbox.py` and adapter flags, child-env reading, and session/rollout discovery in `src/swe_ai_bench/adapters.py`. Run `make test` and confirm all Group 2 tests pass.
- [x] **Step 2.3 (Refactor & Verify)**: Audit symlink/path safety and adapter compatibility with `refiner.py` and existing mocks; run `make verify` (must exit 0).

### Execution Group 3: `runner.py` + `cli.py` + `report.py` (TDD)
- [x] **Step 3.1 (Red)**: Update `tests/test_matrix_hardening.py` (`HARNESS_SCHEMA_VERSION == "2026-12-12.v1.6"`), `tests/test_runner_and_report.py` (pre-cleanup `transcript.jsonl` persistence and `_spy_parse` backward compatibility), and `tests/test_report_progressive_disclosure.py` (Tier 2.1 `(+K verified on timeout)`, Tier 2.2 `think` & `⚠ CW unmeasured`, Tier 2.3 `Context (T1 / Peak)` & `Tool Mix (R/E/B)` with `-` legacy fallback, Tier 4.1 & 4.4 `_METRIC_FORMULA_ROWS`). Create `tests/test_rescore_and_diagnostics_v16.py` covering Story 7 and CLI contracts (`run --isolate-global-config`, `content_hash` separation, user-hook warning suppression, `report --rescore`, `--pricing` with `cache_write_1h` & fail-fast exit `2`, `--estimate-unmeasured-cache-writes --cache-write-ttl 5m|1h`, overwrite exit `2`, `artifact_dir`/log symlink & traversal rejection, `allow_host_transcript_lookup=False`, and `cli_missing`/`telemetry_source=="missing"` preservation). Run `make test` and confirm expected failures.
- [x] **Step 3.2 (Green)**: Implement `runner.py` (`HARNESS_SCHEMA_VERSION`, `isolate_global_config`, transcript persistence before sandbox exit, `v1.6` field population), `cli.py` (new flags and fail-fast exit `2` checks), and `report.py` (`rescore_records()`, `_aggregate_groups()` additive metrics, and Markdown/HTML Tier 2 & Tier 4 diagnostics). Run `make test` and confirm all Group 3 tests pass.
- [x] **Step 3.3 (Refactor & Verify)**: Confirm zero broken Markdown/HTML tables, strict escaping, and clean lint/typecheck; run `make verify` (must exit 0).

### Execution Group 4: Documentation & Evals
- [x] **Step 4.1**: Update `docs/FEATURE-MAP.md` (Section 3 `run` and `report` entries for `--isolate-global-config`, `--rescore`, `--pricing`, `--estimate-unmeasured-cache-writes`, `--cache-write-ttl`, `v1.6.0` telemetry parity, and Tier 2/4 diagnostics) and `README.md` (explicit 4-rate pricing & 1h TTL table, `ClaudeCodeAdapter` `stream-json` & `CodexAdapter` rollout details, `--isolate-global-config`, `report --rescore`, and `v1.6.0` diagnostics).
- [x] **Step 4.2**: Regenerate `docs/INDEX.md` via `python3 .sdlc/scripts/generate_docs_index.py` and run full verification gates (`make verify`, `make eval`, `python3 .sdlc/scripts/check_docs_chain.py --require-plan-for-code --base main`, `python3 .sdlc/scripts/check_agents_md.py`, and `python3 .sdlc/scripts/agent_surfaces.py check` — all must exit 0).

### Execution Group 5: Archive Re-Scoring & Live `kais-v15` Benchmark Re-Run
- [x] **Step 5.1**: Run non-destructive `swe-ai-bench report --rescore` on `bench-results/kais-v15/results.jsonl` into gitignored `bench-results/kais-v15-rescored-v16/` and sensitivity run with `--estimate-unmeasured-cache-writes --cache-write-ttl 1h` into gitignored `bench-results/kais-v15-rescored-cw1h/`; verify `bench-results/kais-v15/results.jsonl` SHA-256 is unchanged and check `thinking_tokens`, `cache_read_tokens`, `cache_write_unmeasured`, `estimated_cache_write_tokens`, and `estimated_cost_usd` deltas.
- [x] **Step 5.2**: Run a 1-task auth smoke check (`TASK-001-358710a` in `bench-tasks/kais-v15` against target repo `../kais`) under `--isolate-global-config --sandbox-isolation full` into gitignored `bench-results/kais-v16-smoke/` to verify `agy` auth succeeds cleanly and initial context drops vs. `kais-v15`.
- [x] **Step 5.3**: Run the full 5-task x 3-config `kais-v15` matrix (`agy-opus-5.5-high`, `agy-gemini-4-neon-medium`, `agy-gemini-4-neon-high` across `TASK-001-358710a`..`TASK-005-0f24e75` against `../kais`) with `--isolate-global-config` into gitignored `bench-results/kais-v16-isolated/`.
- [x] **Step 5.4**: Produce a side-by-side comparison summary of `kais-v15` (original), `kais-v15-rescored-v16`, and `kais-v16-isolated` (Pass@1, verified-on-timeout, initial/peak context, thinking tokens, cache hit, CPRT, wall-clock latency, and tool mix) and verify `git status` remains clean of benchmark artifacts (`bench-results/` gitignored).

### Execution Group 6: Ship (Stage 5, `pr-review` only)
- [x] **Ship**: `pr-review` ticks this box and, in the same edit, sets `status: shipped` and `shipped: <sha>` (the implementation commit) on the feature branch before the merge. The engineer never ticks it.

---

## 4. Risk Matrix & Mitigations

| Risk | Severity | Mitigation Strategy |
| :--- | :--- | :--- |
| Keychain or external-helper auth failure under `--isolate-global-config` | High | Preserve real `HOME` for `claude` (`--setting-sources` + `--strict-mcp-config`), copy non-symlink allowlisted auth files with `0o600` perms for `agy` and `codex`, and gate Group 5.3 behind the Group 5.2 1-task auth smoke check. |
| Double-counting `assistant` chunks and `result` totals in Claude `stream-json` | High | Deduplicate `assistant` events by `message.id` retaining the last snapshot, prefer `result` when present without adding `assistant` sums, and verify explicitly in `tests/test_telemetry_v16.py`. |
| Path traversal or symlink escape in `--rescore` (`artifact_dir` / logs) or isolated auth copies | High | Validate `not os.path.islink()` and `.resolve().relative_to(archive_root.resolve())` on `artifact_dir` and each log file during `--rescore` (`allow_host_transcript_lookup=False`), and validate non-symlink path components from source config root downward during auth staging. |
| Accidental in-place overwrite of `bench-results/*/results.jsonl` during `--rescore` | High | Resolve `(output_dir / "results.jsonl").resolve() == input_path.resolve()` and exit with code `2` before any write. |
| Breaking existing callers, `refiner.py`, or `_spy_parse` test doubles | Medium | Keep new kwargs defaulted (`isolate_global_config=False`, `tool=""`), pass isolation kwargs from `execute()` only when active, and read additive telemetry dict keys with `.get(..., 0/False)` in `runner.py`. |
| Legacy pre-`v1.6.0` `results.jsonl` compatibility or Tier 2 table clutter | Medium | Default all 11 additive `models.py` fields safely in `from_dict()` and render `-` in Tier 2.3 `Context (T1 / Peak)` and `Tool Mix (R/E/B)` when legacy records lack those metrics. |

---

## 5. Proof of Correctness & Harness

- [x] **Command**: `make verify` exits code `0` (docs chain, index, directives, agent surfaces, boundaries, feature map, syntax, Ruff/mypy, full unit/integration tests, diff-scoped TODO gate).
- [x] **Command**: `make eval` exits code `0`.
- [x] **Command**: `python3 .sdlc/scripts/check_docs_chain.py --require-plan-for-code --base main` exits code `0`.
- [x] **Command**: `python3 .sdlc/scripts/check_agents_md.py && python3 .sdlc/scripts/agent_surfaces.py check` exits code `0`.
- [x] **Unit & Integration Tests**: All new tests in `tests/test_telemetry_v16.py`, `tests/test_isolation_adapters_v16.py`, and `tests/test_rescore_and_diagnostics_v16.py` plus all existing suites (`tests/test_models_and_telemetry.py`, `tests/test_sandbox_and_miner.py`, `tests/test_runner_and_report.py`, `tests/test_matrix_hardening.py`, `tests/test_report_progressive_disclosure.py`, `tests/test_miner_representative.py`, `tests/test_prompt_quality.py`, `tests/test_prompt_refiner.py`) pass with zero skips or weakened invariants.
- [x] **Archive & Live Benchmark Proof**: Group 5 rescore (`bench-results/kais-v15-rescored-v16`, `bench-results/kais-v15-rescored-cw1h`) leaves `bench-results/kais-v15/results.jsonl` byte-identical, 1-task smoke check passes auth under `--isolate-global-config`, and full 5-task x 3-config `kais-v16-isolated` run completes with side-by-side comparison recorded.
- [x] **Zero Anti-Shortcuts**: Zero `TODO`, `FIXME`, placeholder stubs, or mocked production code paths.

---

## 6. Adversarial Review & Sign-Off

- **Plan Gate Verdict**: [x] PASSED by `adversarial-review` (`@verifier` Pass 1: `VERDICT: pass`, 0 findings)
- **Sign-off**: [x] Approved by @cc4i on 2026-12-12 (`chat:@cc4i approve+finish-the-intent`)
