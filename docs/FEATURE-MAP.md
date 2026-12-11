# Benchmark AI for SWE Feature Map

**Verified against `8f7c0f1` (2026-12-10).**

Living user-facing and developer-facing surface inventory for **Benchmark AI for SWE**.
`.sdlc/scripts/check_feature_map.py` enforces that branches modifying surface paths defined in `.sdlc/surface.json` update this file (or provide a `Feature-map: none - <reason>` git commit trailer).

---

## 1. Developer Commands (`Makefile`)

- `make verify`: Full local verification loop (docs chain, index, directives, surfaces, boundaries, feature map, syntax, tests, TODO gate).
- `make verify-fast`: Fast verification loop (staged/affected tests and staged TODO gate).
- `make test`: Run Python unit and end-to-end test suite (`PYTHONPATH=src:.`).
- `make lint` / `make format`: Artifact and directive checks plus optional Ruff/mypy checks.
- `make eval`: Continuous AI regression evaluation suite (`evals/run_evals.py`).
- `make check-bands`: Stage 6 statistical control bands evaluator (`.sdlc/bands.yaml`).
- `make doctor`: Read-only workspace health diagnostic (`.sdlc/scripts/sdlc_doctor.py`).
- `make audit`: Docs chain, directives, boundaries, and feature-map checks.
- `make update-sdlc`: Safely upgrade managed SDLC scripts and templates (`.sdlc/scripts/update-sdlc.sh`).
- `make new-intent TITLE="..."`: Scaffold `docs/intent/YYYY-MM-DD-<slug>-intent.md`.
- `make clean`: Remove Python caches and build artifacts while preserving `.venv`.

## 2. Automation & SDLC Gates (`.sdlc/scripts/`)

- Dual-harness safety guard: `.sdlc/scripts/agent_guard.py` + `.sdlc/guard.json` (`.claude/settings.json` & `.agents/hooks.json`); `.sdlc/scripts/agent_surfaces.py` keeps skills, subagents, and adapters consistent.
- Docs & directive gates: `.sdlc/scripts/check_docs_chain.py`, `.sdlc/scripts/generate_docs_index.py`, `.sdlc/scripts/check_agents_md.py`, `.sdlc/scripts/check_todos.py`, `.sdlc/scripts/sdlc_doctor.py`.
- Configurable Tier 2 gates: `.sdlc/scripts/check_feature_map.py`, `.sdlc/scripts/mypy_ratchet.py`, `.sdlc/scripts/check_affected_tests.py`, `.sdlc/scripts/check_boundaries.py`.

## 3. Benchmark CLI (`python3 -m swe_ai_bench`)

- `mine-tasks`: Mine representative benchmark tasks from a target Git repository (`--max-commits`, `--history-mode auto|commits|merges` with merge-commit deduplication, `--strategy balanced|recent`, 7-step code/test/noise classification, `--prompt-hints dir|none|files` with AST/regex public interface hints, monorepo `--include-path`/`--exclude-path`/`--lang` scoping, `--auto-test-cmd` emitting `go test -v` for Go, opt-in `--verify`/`--verify-cmd` worktree `FAIL_TO_PASS` + oracle checks, `--dry-run`, idempotent re-mining/`--overwrite`, and v1.2 `meta.json` taxonomy/provenance metadata; Python `## Expected Interface` hints are suppressed only when the commit text names the symbol and every parameter, verification-stat lines are stripped from mined prompts, and zero-body commits receive `sparse_commit_message`).
- `init-task`: Scaffold a curated task folder (`base_commit.txt`, `prompt.md`, `test_patch.diff`, `ground_truth.diff`).
- `run`: Validate `--matrix`, `--pricing`, `--timeout` (default `600`, `1..86400`), `--repeats` (`1..100`), `--concurrency` (`1..64`), `--sandbox-isolation` (`hooks|full|none`, default `hooks`), `--test-cmd`, and `--lint-cmd` fail-fast (exit `2`), execute `(Tool x Model x Task x Trial)` matrices in contamination-free `base_commit` snapshots (read-only `git read-tree`/`checkout-index` + standalone single-commit `git init`, POSIX process-group timeout cleanup, native `antigravity`/`claude-code`/`codex` adapters and safe `argv`/`command_template`, cached once-per-task F2P/P2P baselines with polyglot parsing, prompt-cache telemetry & configurable pricing, strict timeout-as-fail with post-kill diagnostics, content-hashed slot-supersede resume, and per-run forensic artifacts under `runs/<safe_run_id>/`), and atomically emit `results.jsonl`, `report.md`, `report.html`, and multi-active `LIVE_STATUS.md`. Amendments A1 and A2 add unique `swebench_<hex>` sandbox roots, run-token + sandbox-cwd process reaping, sandbox-local remapping of editable workspace packages, target-repo hook/rule isolation with pre-verify byte/symlink restore and read-only user-global hook warnings, `verification_error` (never cached, excluded from scoring) and `hook_blocked` failure classes (`EfficiencyMetrics.hook_denials`), source-only churn, a harness schema version + isolation mode in `content_hash`, and a `## Benchmark Execution Constraints` block (hard timeout, autonomous benchmark mode, targeted tests only, foreground commands) appended to every agent prompt.
- `report`: Regenerate Markdown and interactive HTML reports from `results.jsonl` with `config_id` grouping, Axis 2 `canonical_model` pairing, resolved-only cohort scoring and symmetric `1.0x` churn, measured-telemetry gating (`tok_eligible`/`cprt_eligible`), Wilson 95% CI / `pass@k` / `pass^k`, `Cache Hit %`, `Failure Reason` (including `timeout (tests pass)`, `timeout (N hook denials)`, and `hook_blocked (N denials)`), a Per-Task `F2P` column, `verification_error` exclusion notes, stratified Category/Difficulty/Language breakdowns, and an offline inline SVG Accuracy-vs-CPRT Pareto chart.
- `monitor`: Inspect or stream live conversation transcripts across `$ANTIGRAVITY_BRAIN_DIR` or Antigravity CLI and IDE brain directories.
