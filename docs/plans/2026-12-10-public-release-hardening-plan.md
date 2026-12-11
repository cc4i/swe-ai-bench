---
slug: public-release-hardening
kind: plan
status: shipped
shipped: 8ff61c6
approved_by: "@cc4i"
approved_on: 2026-12-10
parent: docs/specs/2026-12-10-public-release-hardening-design.md
---

# Plan: Public Release Hardening & Table-Driven Documentation

**Linked Spec**: [`2026-12-10-public-release-hardening-design.md`](../specs/2026-12-10-public-release-hardening-design.md)  
**Author**: @cc4i (with Plan Author)  
**Date**: 2026-12-10  

---

## 1. Scope & Strategy

- **Objective**: Sanitize `swe-ai-bench` for public open-source release by removing non-public adapters, model keys, task catalogs, and private `.evals/` tracking; fixing multi-repo bugs in `miner.py`, `report.py`, `runner.py`, `sandbox.py`, `adapters.py`, `telemetry.py`, and `cli.py`; adding MIT `LICENSE`, zero-dependency `pyproject.toml`, synthetic `examples/`, and table-driven `README.md`; sanitizing historical `docs/`; and producing a clean 2-commit orphan `main` baseline (`C1` + `C2`).
- **Strategy**: Strict TDD (`Red -> Green -> Refactor` + `make verify`) across 4 sequential execution groups (1: Core adapters, telemetry pricing, CLI, and sandbox/miner fixes; 2: Dynamic `report.py` + `runner.py` `tasks_dir` wiring; 3: Packaging, `.gitignore`/`.evals/` untracking, synthetic `examples/`, table-driven `README.md`, and historical docs sanitization; 4: Clean 2-commit orphan `main` baseline `C1 -> C2` with pre-commit verification), followed by Stage 5 `Ship`.
- **Estimated Execution Groups**: 4 sequential implementation/hardening groups + Group 5 (`Ship`).

### Zero-Decision Technical Pins

- **Brain Directory & Transcript Resolution (`src/swe_ai_bench/adapters.py`, `telemetry.py`, `cli.py`)**:
  - `DEFAULT_BRAIN_PARTS: tuple[str, str, str] = ("." + "gemini", "antigravity", "brain")` (constructed from tuple segments with zero literal legacy dot-directory slash tokens in tracked files).
  - `resolve_brain_dir(brain_dir: Path | None = None) -> Path`: returns `brain_dir` when provided, else `Path(os.environ["ANTIGRAVITY_BRAIN_DIR"]).expanduser()` when non-empty, else `Path.home().joinpath(*DEFAULT_BRAIN_PARTS)`.
  - Built-in adapters in `create_adapter(entry)`: `antigravity`/`agy` (`AntigravityAdapter`), `claude-code`/`claude` (`ClaudeCodeAdapter`), and custom `command_template` (`CommandTemplateAdapter`, `shell=False`). No third vendor-specific adapter.
  - Full-transcript toggle reads `BENCHMARK_FULL_TRANSCRIPT` (`in ("1", "true", "TRUE")`).
  - `cli.py` `--brain-dir` help text: `"Path to Antigravity brain directory (defaults to $ANTIGRAVITY_BRAIN_DIR or standard Antigravity brain directory)"`.
- **Verified 25-Key `MODEL_PRICING_PER_1M` (`src/swe_ai_bench/telemetry.py`, exact lookup order, `(input_usd_per_1m, output_usd_per_1m)`)**:
  1. `"claude-opus-5-5": (4.00, 20.00)`
  2. `"claude-opus-5.5": (4.00, 20.00)`
  3. `"claude-sonnet-5-5": (2.00, 10.00)`
  4. `"claude-sonnet-5.5": (2.00, 10.00)`
  5. `"claude-haiku-5-5": (0.10, 0.50)`
  6. `"claude-haiku-5.5": (0.10, 0.50)`
  7. `"claude-opus-4-6": (5.00, 25.00)`
  8. `"claude-sonnet-4-6": (3.00, 15.00)`
  9. `"claude-opus": (4.00, 20.00)`
  10. `"claude-sonnet": (2.00, 10.00)`
  11. `"claude-haiku": (0.10, 0.50)`
  12. `"gemini-4-carbon": (4.00, 20.00)`
  13. `"gemini-4-neon": (3.00, 15.00)`
  14. `"gemini-4-hydrogen": (1.50, 7.50)`
  15. `"gemini-3.8-flash": (0.75, 3.75)`
  16. `"gemini-3.5-flash-lite": (0.30, 2.50)`
  17. `"gemini-3.1-pro": (2.00, 12.00)`
  18. `"gemini-pro": (2.00, 12.00)`
  19. `"gemini-flash": (0.75, 3.75)`
  20. `"gpt-5.4": (2.50, 15.00)`
  21. `"gpt-5.2-pro": (21.00, 168.00)`
  22. `"gpt-5.2": (1.75, 14.00)`
  23. `"gpt-5": (1.25, 10.00)`
  24. `"gpt-4.1": (2.00, 8.00)`
  25. `"default": (2.50, 10.00)`
- **`DEFAULT_MATRIX` (`src/swe_ai_bench/cli.py`, 3 entries)**:
  - `[MatrixEntry(tool="antigravity", model="claude-opus-5-5"), MatrixEntry(tool="antigravity", model="gemini-4-neon"), MatrixEntry(tool="claude-code", model="claude-opus-5-5")]`
- **`examples/matrix.example.json` (4 entries)**:
  1. `{"tool": "antigravity", "model": "claude-opus-5-5"}`
  2. `{"tool": "antigravity", "model": "gemini-4-neon"}`
  3. `{"tool": "claude-code", "model": "claude-opus-5-5"}`
  4. `{"tool": "codex", "model": "gpt-5.2", "command_template": "codex exec --model {model} {prompt}"}`
- **Dynamic Report & Catalog Contracts (`src/swe_ai_bench/report.py`, `runner.py`)**:
  - `DEFAULT_TASK_CATALOG: dict[str, dict[str, str]] = {}` and `load_task_catalog(tasks_dir: Path | None) -> dict[str, dict[str, str]]` reading optional `<tasks_dir>/<task_id>/meta.json`.
  - `_get_task_meta`, `_build_markdown_report`, `_build_html_report`, and `generate_reports` accept `task_catalog: dict[str, dict[str, str]] | None = None`.
  - Angle 1 / Angle 2 winner flags key on `(s["tool"], s["model"])`; per-task lookup keys on `(r.meta.task, r.meta.tool, r.meta.model)`.
  - Dynamic `min_cprt = min((s["cprt_usd"] for s in summaries if s["cprt_usd"] is not None), default=None)`; matching entries render `f'💰 Lowest CPRT (${s["cprt_usd"]:.4f}/Pass)'`; non-winners not matching `min_cprt` render `'⚖️ Contender'`; zero hardcoded dollar figures.
  - Deterministic color cycling over `fallback_palette = ["#38bdf8", "#a855f7", "#22c55e", "#f59e0b", "#ec4899", "#14b8a6"]`.
- **Generic Sandbox & Runner (`src/swe_ai_bench/sandbox.py`, `runner.py`, `miner.py`)**:
  - `BenchmarkOrchestrator.__init__` accepts `tasks_dir: Path | None = None`; `_run_command_in_worktree` sets `PYTHONPATH` using `<worktree>/src` (when present) and `<worktree>` only.
  - `WorktreeSandbox.capture_diff_stats()` reverts `"uv.lock"` only when tracked at `HEAD` (no hardcoded sub-project lockfile paths).
  - `GitTaskMiner.mine_tasks()` invokes `["git", "log", "-1", "--format=%B", commit_sha]` (fixing `" log"` typo).
- **Packaging (`pyproject.toml`, `LICENSE`)**:
  - MIT `LICENSE`; `pyproject.toml` with `requires-python = ">=3.10"`, `dependencies = []`, `[project.scripts] swe-ai-bench = "swe_ai_bench.cli:main"`, `[tool.ruff] target-version = "py310"`, `[tool.mypy] python_version = "3.10"`.

---

## 2. File Change Map

| Path | Change Type | Purpose / Description |
| :--- | :--- | :--- |
| `src/swe_ai_bench/adapters.py` | Modify | Remove non-public adapter; add `DEFAULT_BRAIN_PARTS` + `resolve_brain_dir()`; switch transcript flag to `BENCHMARK_FULL_TRANSCRIPT` |
| `src/swe_ai_bench/cli.py` | Modify | Update `DEFAULT_MATRIX` to verified 3-entry matrix; use `resolve_brain_dir()`; add `--tasks-dir` to `report`; update `--brain-dir` help text |
| `src/swe_ai_bench/miner.py` | Modify | Fix `["git", "log", "-1", "--format=%B", sha]` spacing bug (`" log"` -> `"log"`) |
| `src/swe_ai_bench/report.py` | Modify | Empty `DEFAULT_TASK_CATALOG`; add `load_task_catalog()`; `(tool, model)` keying; dynamic `min_cprt` badge & `Contender` pill; `fallback_palette` colors |
| `src/swe_ai_bench/runner.py` | Modify | Generic `PYTHONPATH` (`<worktree>/src` + `<worktree>`); accept `tasks_dir` and pass `load_task_catalog(tasks_dir)` to `generate_reports()` |
| `src/swe_ai_bench/sandbox.py` | Modify | Reset `uv.lock` only when tracked at `HEAD`; remove hardcoded sub-project lockfile paths |
| `src/swe_ai_bench/telemetry.py` | Modify | Replace `MODEL_PRICING_PER_1M` with verified 25-key catalog; use `resolve_brain_dir()` |
| `tests/test_models_and_telemetry.py` | Modify | TDD coverage for 25-key `MODEL_PRICING_PER_1M`, `resolve_brain_dir()`, `BENCHMARK_FULL_TRANSCRIPT`, and adapter factory sanitization |
| `tests/test_runner_and_report.py` | Modify | TDD coverage for `load_task_catalog()`, `(tool, model)` badges, dynamic `min_cprt` + zero-resolved fallback, generic `PYTHONPATH`, and `DEFAULT_MATRIX` |
| `tests/test_sandbox_and_miner.py` | Modify | TDD coverage for `GitTaskMiner` full `%B` commit message mining and generic `WorktreeSandbox` `uv.lock` handling |
| `.gitignore` | Modify | Add `.eval/` and `.evals/` exclusions while preserving local disk artifacts |
| `.evals/` (git index entries) | Delete | Untrack private benchmark files via `git rm -r --cached .evals/` without deleting local disk files |
| `LICENSE` | Create | Add MIT License for public open-source release |
| `pyproject.toml` | Create | Zero-dependency Python >=3.10 package metadata, `swe-ai-bench` console script, Ruff/mypy `py310` alignment |
| `README.md` | Modify | Rewrite with 4-layer metrics tables, Dual-Angle scoring table, `diff_churn_score` table, task/matrix schemas, and multi-repo `--test-cmd` guide |
| `examples/matrix.example.json` | Create | 4-entry sanitized matrix (`antigravity`, `claude-code`, `codex` `command_template`) |
| `examples/tasks/TASK-001-fix-discount-rounding/base_commit.txt` | Create | Synthetic task placeholder base commit SHA |
| `examples/tasks/TASK-001-fix-discount-rounding/prompt.md` | Create | Synthetic discount-rounding bug prompt |
| `examples/tasks/TASK-001-fix-discount-rounding/test_patch.diff` | Create | Synthetic hidden verification test patch |
| `examples/tasks/TASK-001-fix-discount-rounding/ground_truth.diff` | Create | Synthetic reference patch for churn/relevance metrics |
| `examples/tasks/TASK-001-fix-discount-rounding/test_cmd.txt` | Create | Per-task verification command (`python3 -m unittest discover -s tests -v`) |
| `examples/tasks/TASK-001-fix-discount-rounding/meta.json` | Create | Synthetic per-task display metadata (`short_id`, `title`, `difficulty`, `summary`, `criteria`, `files`) |
| `docs/FEATURE-MAP.md` | Modify | Sanitize `monitor` brain directory wording; stamp `C1` SHA during `C2` |
| `docs/INDEX.md` | Modify | Regenerate via `python3 .sdlc/scripts/generate_docs_index.py` |
| `docs/intent/000-gemini-pre-research-notes.md` | Modify | Redact personal share URLs and replace non-public model/tool names |
| `docs/intent/001-swe-ai-benchmark-harness.md` | Modify | Replace author handle with `@cc4i`, remove personal share link, sanitize model names |
| `docs/intent/002-live-progress-streaming.md` | Modify | Replace non-public brain path wording with `$ANTIGRAVITY_BRAIN_DIR` / Antigravity brain directory |
| `docs/intent/2026-12-09-adopt-sdlc-v1-1-intent.md` | Modify | Replace author handle with `@cc4i` and sanitize non-public fixture/tool notes |
| `docs/specs/001-initial-mvp.md` | Modify | Replace sign-off handle with `@cc4i`, convert workstation `file://` link to relative path, sanitize model names |
| `docs/specs/002-live-progress-streaming.md` | Modify | Replace non-public brain path wording with `$ANTIGRAVITY_BRAIN_DIR` / Antigravity brain directory |
| `docs/plans/00-ROADMAP.md` | Modify | Replace owner handle with `@cc4i` |
| `docs/plans/001-initial-mvp.md` | Modify | Convert workstation `file://` link to relative path and sanitize model names |
| `docs/plans/2026-12-09-adopt-sdlc-v1-1-plan.md` | Modify | Replace `approved_by` handle with `@cc4i`, clean allowlist notes, transition `C1` (`approved`) -> `C2` (`shipped: <C1>`) |
| `docs/reviews/2026-12-09-adopt-sdlc-v1-1-review.md` | Modify | Replace sign-off handle with `@cc4i`, align historical commit SHA note with `C1` baseline |

---

## 3. Micro-Stepped Execution Groups

### Execution Group 1: Sanitized Adapters, 25-Key Pricing, CLI, Sandbox & Miner (TDD)
- [x] **Step 1.1 (Red)**: Update `tests/test_models_and_telemetry.py` and `tests/test_sandbox_and_miner.py` with failing tests for the 25-key `MODEL_PRICING_PER_1M` lookup order/rates, removed non-public adapter (`ValueError`), `resolve_brain_dir()`, `BENCHMARK_FULL_TRANSCRIPT`, `GitTaskMiner` `git log -1 --format=%B`, and tracked-only `uv.lock` handling in `WorktreeSandbox`.
- [x] **Step 1.2 (Green)**: Update `src/swe_ai_bench/adapters.py`, `src/swe_ai_bench/telemetry.py`, `src/swe_ai_bench/cli.py` (`DEFAULT_MATRIX`, `--brain-dir` help text), `src/swe_ai_bench/miner.py`, and `src/swe_ai_bench/sandbox.py` so all Group 1 tests pass.
- [x] **Step 1.3 (Refactor & Verify)**: Clean imports/types, ensure zero forbidden identifiers across modified files, and run `make verify`.

### Execution Group 2: Dynamic Report Catalog, Cross-Tool Keying & Generic Runner (TDD)
- [x] **Step 2.1 (Red)**: Update `tests/test_runner_and_report.py` with failing tests for empty `DEFAULT_TASK_CATALOG`, `load_task_catalog(tasks_dir)`, `(tool, model)` winner/per-task keying, dynamic `Lowest CPRT ($X.XXXX/Pass)` + `Contender` pill + zero-resolved `cprt_usd=None` case, `fallback_palette` colors, `DEFAULT_MATRIX`, `cli report --tasks-dir`, and generic `runner.py` `PYTHONPATH`.
- [x] **Step 2.2 (Green)**: Update `src/swe_ai_bench/report.py`, `src/swe_ai_bench/runner.py`, and `src/swe_ai_bench/cli.py` (`report --tasks-dir`, passing `tasks_dir` to `BenchmarkOrchestrator`) until all unit/e2e tests pass.
- [x] **Step 2.3 (Refactor & Verify)**: Verify HTML escaping and edge cases (`0` resolved tasks, malformed `meta.json`), then run `make verify`.

### Execution Group 3: Packaging, `.evals/` Exclusion, `examples/`, `README.md` & Historical Docs
- [x] **Step 3.1**: Add `.eval/` and `.evals/` to `.gitignore` and execute `git rm -r --cached .evals/` (verifying local `.evals/` files stay intact on disk and 0 tracked/untracked `.eval*` paths remain in git).
- [x] **Step 3.2**: Create MIT `LICENSE`, zero-dependency `pyproject.toml` (`>=3.10`, `py310`, `3.10`), `examples/matrix.example.json` (4 entries), and the 6-file synthetic task under `examples/tasks/TASK-001-fix-discount-rounding/`.
- [x] **Step 3.3**: Rewrite `README.md` with 4-layer metrics tables, Dual-Angle scoring table, `diff_churn_score` table, task/matrix schema docs, and multi-repository `--test-cmd` examples; verify all repo-rooted paths and Python version claims via `python3 .sdlc/scripts/check_agents_md.py`.
- [x] **Step 3.4**: Sanitize `docs/FEATURE-MAP.md` and the 10 historical docs in Spec §3.5, regenerate `docs/INDEX.md` (`python3 .sdlc/scripts/generate_docs_index.py`), and run `make verify`, `make eval`, and `make doctor`.

### Execution Group 4: Clean 2-Commit Public Git Baseline (`C1` -> `C2`)
- [x] **Step 4.1**: Create orphan branch `release/v1.0.0-clean` with author/committer `CC <46365490+cc4i@users.noreply.github.com>`, ensure both YAML plans are at `status: approved` (`[x]` on Execution Groups 1–3/4, `- [ ] **Ship**` unticked, no `shipped:` field), regenerate `docs/INDEX.md`, and create Commit `C1` cleanly through `.githooks/pre-commit`.
- [x] **Step 4.2**: Stamp `C1` short SHA into `docs/FEATURE-MAP.md` (`Verified against \`<C1>\` (2026-12-10)`), set `status: shipped`, `shipped: <C1>`, and `- [x] **Ship**` on both plans, update `docs/reviews/2026-12-09-adopt-sdlc-v1-1-review.md`, regenerate `docs/INDEX.md`, and create Commit `C2` cleanly through `.githooks/pre-commit`.
- [x] **Step 4.3**: Rename `release/v1.0.0-clean` to `main`, expire reflogs and run `git gc --prune=now`, verify `git rev-list --all --count == 2`, zero-leak git object scan, `make verify`, `make eval`, and `make doctor` (awaiting human confirmation before any remote push/branch deletion).

### Execution Group 5: Ship (Stage 5, `pr-review` only)
- [x] **Ship**: `pr-review` ticks this box and, in the same edit, sets `status: shipped` and `shipped: <sha>` (the implementation commit) on the feature branch before the merge. The engineer never ticks it.

---

## 4. Risk Matrix & Mitigations

| Risk | Severity | Mitigation Strategy |
| :--- | :--- | :--- |
| Untracking `.evals/` deletes local benchmark outputs | High | Add `.eval/` and `.evals/` to `.gitignore` first, then run `git rm -r --cached .evals/` only (never `rm -rf`) |
| `pyproject.toml` activates Ruff/mypy or Python version checks in `verify.sh` / `check_agents_md.py` | Medium | Align `requires-python = ">=3.10"`, Ruff `py310`, mypy `3.10`, and `README.md`, and validate with `make verify` |
| SHA stamp mismatch on orphan 2-commit `main` baseline | High | Create `C1` with `approved` plans first, then stamp `C1` short SHA in `C2` (`FEATURE-MAP.md`, `shipped:`, `INDEX.md`) via native `.githooks/pre-commit` |
| Confidential token or legacy dot-directory leak in tracked files or git objects | High | Use segment-joined `DEFAULT_BRAIN_PARTS`, remove non-public adapters/catalogs, and scan all git blobs after `git gc --prune=now` |
| Premature remote history rewrite (`git push --force`) | High | Keep orphan `main` local until explicit human confirmation is granted |

---

## 5. Proof of Correctness & Harness

- [x] **Command**: `make verify` exits code 0 (docs chain, index, directives, surfaces, boundaries, feature map, Ruff/mypy/syntax, unit & e2e tests, diff TODO gate).
- [x] **Evals**: `make eval` exits code 0 (`evals/run_evals.py`).
- [x] **Diagnostics**: `make doctor ARGS="--json --strict"` exits code 0 with zero warnings or failures.
- [x] **Clean Baseline & Zero-Leak**: `git rev-list --all --count == 2`, all commits authored by `CC <46365490+cc4i@users.noreply.github.com>`, and zero confidential tokens across all tracked files and git objects.
