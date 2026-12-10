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

- `mine-tasks`: Mine representative benchmark tasks from a target Git repository (`--max-commits`, `--history-mode auto|commits|merges`, `--strategy balanced|recent`, 7-step code/test/noise classification, `--prompt-hints dir|none|files` with AST/regex public interface hints, monorepo `--include-path`/`--exclude-path`/`--lang` scoping, `--auto-test-cmd`, opt-in `--verify`/`--verify-cmd` worktree `FAIL_TO_PASS` + oracle checks, `--dry-run`, idempotent re-mining/`--overwrite`, and v1.2 `meta.json` taxonomy/provenance metadata).
- `init-task`: Scaffold a curated task folder (`base_commit.txt`, `prompt.md`, `test_patch.diff`, `ground_truth.diff`).
- `run`: Validate `--matrix` fail-fast, execute `(Tool x Model x Task)` benchmark matrices in isolated `git worktree` sandboxes (preserving target-repo `.venv` for verification, enforcing worktree containment in `apply_patch()`, and failing closed when `test_patch.diff` cannot apply), and emit `results.jsonl`, `report.md`, `report.html`, and `LIVE_STATUS.md`.
- `report`: Regenerate Markdown and interactive HTML reports (including timeout badges, `.diff-easy`/`.diff-medium`/`.diff-hard`/`.diff-standard` badge styling, and `meta.json` catalog metadata) from `results.jsonl`.
- `monitor`: Inspect or stream live conversation transcripts across `$ANTIGRAVITY_BRAIN_DIR` or Antigravity CLI and IDE brain directories.
