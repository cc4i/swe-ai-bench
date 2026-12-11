---
slug: quickstart-antigravity-reliability
kind: plan
status: shipped
shipped: 5402334
approved_by: "@cc4i"
approved_on: 2026-12-10
parent: docs/specs/2026-12-10-quickstart-antigravity-reliability-design.md
---

# Plan: Quickstart & Antigravity Reliability

**Linked Spec**: [`2026-12-10-quickstart-antigravity-reliability-design.md`](../specs/2026-12-10-quickstart-antigravity-reliability-design.md)  
**Author**: @cc4i (with Plan Author)  
**Date**: 2026-12-10  

---

## 1. Scope & Strategy

- **Objective**: Implement all contracts in `docs/specs/2026-12-10-quickstart-antigravity-reliability-design.md` so the `README.md` Quickstart and `AntigravityAdapter` (`agy`) work reliably end-to-end across arbitrary repositories (including polyglot repos with local `.venv` virtualenvs), with accurate JSON/transcript telemetry, dual-directory brain monitoring, accurate `agy` short-slug pricing, `mine-tasks` `meta.json` generation, and visible report timeout indicators.
- **Strategy**: Strict behavioral TDD (`Red -> Green -> Refactor` ending with `make verify`) across 4 sequential implementation/documentation groups plus final Stage 5 `Ship`. Every public symbol, schema rule, pricing rate tuple, CLI exit code, and SDLC lint constraint is pinned below with zero unresolved decisions.
- **Estimated Execution Groups**: 4 sequential TDD implementation/documentation groups + Group 5 (`Ship`).

### Affected Callers & Blast Radius

Audited across `src/swe_ai_bench/` and `tests/` prior to planning:

- `adapters.py` (`resolve_brain_dir`, `DEFAULT_BRAIN_PARTS`, `_resolve_transcript_file`, `summarize_brain_conversations`, `_summarize_tool_call`, `BaseToolAdapter.execute`, `AntigravityAdapter.build_command_and_env`): called by `src/swe_ai_bench/telemetry.py:10,155`, `src/swe_ai_bench/cli.py:124-132,169`, `src/swe_ai_bench/runner.py:197`, `tests/test_models_and_telemetry.py:8-15,210-248,286-322`, `tests/test_runner_and_report.py:9-14,41-47,140-196`.
- `telemetry.py` (`MODEL_PRICING_PER_1M`, `estimate_cost_usd`, `parse_agent_telemetry`): called by `src/swe_ai_bench/runner.py:25,233-240`, `tests/test_models_and_telemetry.py:26-35,119-189,241-248`.
- `sandbox.py` (`WorktreeSandbox.__enter__`, `capture_diff_stats`, `__exit__`) & `runner.py` (`_run_command_in_worktree`, `evaluate_single_run`): called by `src/swe_ai_bench/runner.py:195-240`, `tests/test_sandbox_and_miner.py:103-184`, `tests/test_runner_and_report.py:103-115,367-394`.
- `cli.py` (`DEFAULT_MATRIX`, `_load_matrix_file`, `build_parser`, `_run_monitor`, `main`): called by `tests/test_runner_and_report.py:15,189-216,335-336`.
- `miner.py` (`GitTaskMiner.mine_tasks`): called by `src/swe_ai_bench/cli.py:206,214`, `tests/test_sandbox_and_miner.py:87,109`, `tests/test_runner_and_report.py:64`.
- `report.py` (`_aggregate_groups`, `_build_markdown_report`, `_build_html_report`, `generate_reports`): called by `src/swe_ai_bench/runner.py:20,365`, `src/swe_ai_bench/cli.py:13,236`, `tests/test_runner_and_report.py:26,116-138,310-366`.

### Zero-Decision Technical Pins

- **Adapters & Dual-Dir Brain Discovery (`src/swe_ai_bench/adapters.py`)**:
  - `DEFAULT_CLI_BRAIN_PARTS: tuple[str, str, str] = ("." + "gemini", "antigravity-cli", "brain")`
  - `DEFAULT_BRAIN_PARTS: tuple[str, str, str] = ("." + "gemini", "antigravity", "brain")` (preserved)
  - `resolve_brain_dirs(brain_dir: Path | None = None) -> list[Path]`: explicit `[brain_dir]` > non-empty `$ANTIGRAVITY_BRAIN_DIR` `[Path(env_dir).expanduser()]` > `[Path.home().joinpath(*DEFAULT_CLI_BRAIN_PARTS), Path.home().joinpath(*DEFAULT_BRAIN_PARTS)]`.
  - `resolve_brain_dir(brain_dir: Path | None = None) -> Path`: unchanged signature and precedence (`brain_dir` > `$ANTIGRAVITY_BRAIN_DIR` > `Path.home().joinpath(*DEFAULT_BRAIN_PARTS)`).
  - `BaseToolAdapter.uses_antigravity_brain: bool = False`; `AntigravityAdapter.uses_antigravity_brain: bool = True`.
  - `BaseToolAdapter.execute(...)`:
    - Computes `brain_dirs = resolve_brain_dirs(brain_dir) if (brain_dir is not None or self.uses_antigravity_brain) else []`.
    - Keeps `if stream_progress:` as the outer guard for 1s `step_callback(None, elapsed, active_conv_steps)` ticks and 15s heartbeats, with `for bdir in brain_dirs:` nested inside it so `ClaudeCodeAdapter` and `CommandTemplateAdapter` retain live elapsed ticks and heartbeats.
    - Keys `pre_existing_convs: set[str]` and `seen_counts: dict[str, int]` by `str(child.resolve())` across all existing `brain_dirs`.
    - On `FileNotFoundError`, returns dict including `"transcript_path": None`.
    - On timeout, calls `proc.kill()` followed by `proc.wait(timeout=2.0)` (ignoring timeout/OS errors) before final scan.
    - Runs a post-exit final scan across `brain_dirs` regardless of `stream_progress`, enforcing `(brain_dir is not None or str(child.resolve()) not in pre_existing_convs)` and `tpath.exists()` and `tpath.stat().st_mtime >= wall_start - 1.0`, picking the candidate with the highest transcript `mtime`, and returning `"transcript_path": str(active_transcript_path) if active_transcript_path else None`.
  - `AntigravityAdapter.build_command_and_env()`: returns `["agy", "-p", prompt, "--model", model, "--output-format", "json", "--dangerously-skip-permissions"]`.
  - `_summarize_tool_call(tc)`: inspects `tc.get("args") or tc.get("arguments") or {}` (if `str`, decodes via `json.loads` catching `json.JSONDecodeError` -> `{}`), checks keys `("CommandLine", "Path", "TargetFile", "AbsolutePath", "SearchPath", "Query", "toolAction")`, normalizes via `detail_str = str(detail).strip().strip('"').strip().replace("\n", " ")` **before** empty check and `Path(detail_str).name`.
  - `summarize_brain_conversations(brain_dir=None, limit=5)`: scans all existing `resolve_brain_dirs(brain_dir)`, skips children where `not _resolve_transcript_file(child).exists()`, sorts merged results by transcript `mtime` descending, walks `reversed(lines)` for last valid JSON `dict`, and adds `"conv_dir": str(conv_dir.resolve())` to each summary dict.
- **Telemetry & 31-Key Pricing (`src/swe_ai_bench/telemetry.py`)**:
  - `MODEL_PRICING_PER_1M` inserts 6 exact keys immediately after `"claude-haiku"` and before `"gemini-4-carbon"` (31 keys total, preserving precedence for `claude-opus-4-6`, `gpt-5.2-pro`, and `default`):
    - `"opus-5-5": (4.00, 20.00)`, `"opus-5.5": (4.00, 20.00)`
    - `"sonnet-5-5": (2.00, 10.00)`, `"sonnet-5.5": (2.00, 10.00)`
    - `"haiku-5-5": (0.10, 0.50)`, `"haiku-5.5": (0.10, 0.50)`
  - `parse_agent_telemetry(..., transcript_path: str | Path | None = None, worktree_path: str | Path | None = None)`:
    - Whole-stdout JSON parse first (`stdout.strip()` starting with `{` and ending with `}`); if valid `dict`, process that object once and only line-scan `stderr`; otherwise line-scan `combined.splitlines()` as JSONL.
    - Safe `conversation_id` validation: accept only `isinstance(conv_id, str)` where `cid = conv_id.strip()` satisfies `cid != ""`, `Path(cid).name == cid`, `cid not in (".", "..")`, `"/" not in cid`, and `"\\" not in cid`.
    - Resolve `transcript_full.jsonl` then `transcript.jsonl` across `resolve_brain_dirs()` for each valid `conv_id`, falling back to `Path(transcript_path)` only when stdout produced no existing transcript; deduplicate transcript paths by `Path.resolve()`.
    - Per-line transcript loop wraps `json.loads(t_line)` in `try/except json.JSONDecodeError: continue`, skips non-`dict` rows, counts `PLANNER_RESPONSE` rows (`total_turns = max(total_turns, transcript_turns)`), sums transcript tokens from top-level `input_tokens`/`prompt_tokens` and `output_tokens`/`completion_tokens` + `thinking_tokens` (and nested `usage` dict if top-level absent), and matches lowercase patch-failure keywords (`"replace"`, `"edit"`, `"patch"`, `"write_file"`) against `t_line.lower()` on `ERROR` rows.
    - **Token fallback precedence**: (1) stdout JSON `usage` -> (2) transcript token accumulators (only when `prompt_tokens == 0` / `completion_tokens == 0`) -> (3) regex extraction on `combined` -> (4) `max(250, ...)` / `max(80, ...)` heuristic floor.
    - **Dotfile-safe path normalization & precision**: helper `_normalize_path(raw, worktree_prefixes)` strips whitespace and outer `"`, strips matching `worktree_path` / `worktree_path.resolve()` prefix + `"/"`, strips repeated leading `"./"` using `while p.startswith("./"): p = p[2:]` (never `lstrip("./")`, preserving dotfiles like `.gitignore` and `.github/workflows/ci.yml`), and skips any path that becomes empty after normalization (e.g. `"/wt/"`). Deduplicate remaining absolute paths ending with `"/" + rel` when `rel` is already in `inspected_set`. Match relevant files strictly on path boundaries: `f_norm == r or f_norm.endswith("/" + r)`.
- **Sandbox & Runner (`src/swe_ai_bench/sandbox.py`, `src/swe_ai_bench/runner.py`)**:
  - `WorktreeSandbox._ensure_venv_symlink()` checks `parent_venv.is_dir()` and `not wt_venv.exists() and not wt_venv.is_symlink()`.
  - `WorktreeSandbox.capture_diff_stats()` unlinks `wt_venv` when `is_symlink()` and restores via `self._ensure_venv_symlink()` in `finally:`.
  - `WorktreeSandbox.__exit__()` calls `_restore_parent_venv_editable_pths()`, then guards **both** `.venv` symlink unlinking (`if wt_venv.is_symlink(): wt_venv.unlink(missing_ok=True)`) **and** `git worktree remove --force` + `shutil.rmtree` inside `if self._parent_tmp is not None:`.
  - `BenchmarkOrchestrator._run_command_in_worktree()` sets `VIRTUAL_ENV = str(worktree_path / ".venv")` and prepends `str(worktree_path / ".venv" / "bin")` to `PATH` (handling empty `PATH` without trailing `os.pathsep`) when `(worktree_path / ".venv" / "bin").is_dir()`.
  - `BenchmarkOrchestrator.evaluate_single_run()` passes `transcript_path=exec_res.get("transcript_path")` and `worktree_path=sandbox.worktree_path` to `parse_agent_telemetry()`.
- **CLI Matrix Validation & Monitor (`src/swe_ai_bench/cli.py`, `examples/matrix.example.json`)**:
  - `DEFAULT_MATRIX` uses `("antigravity", "opus-5.5-high")`, `("antigravity", "gemini-4-neon-high")`, `("claude-code", "claude-opus-5-5")`. `examples/matrix.example.json` uses the same valid `agy` slugs plus `claude-code` and `codex`.
  - `_load_matrix_file()` raises `FileNotFoundError` when explicit path is missing and `ValueError` on invalid JSON, non-list/empty root, unknown keys outside `{"tool", "model", "command_template", "env"}`, whitespace-only `tool`/`model`/`command_template`, or `env: null` / non-string env keys/values.
  - `main()` for `run` calls `_load_matrix_file(args.matrix)` **before** `TaskLoader.load_tasks()` / `GitTaskMiner.mine_tasks()`, printing `f"Error: {exc}"` to `sys.stderr` and returning `2` on `(FileNotFoundError, ValueError)`.
  - `monitor --brain-dir` help text: `"Path to Antigravity brain directory (defaults to $ANTIGRAVITY_BRAIN_DIR, or auto-scans Antigravity CLI and IDE brain directories)"` (zero literal Rule 8 legacy token).
  - `_run_monitor()` passes raw `brain_dir=brain_dir` to `summarize_brain_conversations()`, prints `", ".join(str(p) for p in resolve_brain_dirs(brain_dir))`, and seeds `--follow` `seen_counts` across **all** existing valid transcripts in `resolve_brain_dirs(brain_dir)` keyed by `str(child.resolve())`, counting non-empty lines (`sum(1 for ln in tpath.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip())`) to match the poll loop.
- **Miner & Reports (`src/swe_ai_bench/miner.py`, `src/swe_ai_bench/report.py`)**:
  - `GitTaskMiner.mine_tasks()` writes `meta.json` with exact 6 keys:
    - `"short_id"`: `f"TASK-{idx:03d}"`
    - `"title"`: `" ".join(subject.split())` (fallback `task_id`), truncated to `title[:117] + "..."` if `len(title) > 120`
    - `"difficulty"`: `"Standard"`
    - `"summary"`: first non-empty paragraph after line 0 of `body_msg` (fallback `title`), truncated to `summary[:237] + "..."` if `len(summary) > 240`
    - `"criteria"`: `f"Pass tests in {', '.join(test_files[:3])}{' (+more)' if len(test_files) > 3 else ''} (exit code 0, 0 regressions)."`
    - `"files"`: `", ".join(src_files[:5]) + (" (+more)" if len(src_files) > 5 else "")`
  - `report.py`: adds `timed_out_runs` in `_aggregate_groups()`; Markdown escapes `|` as `\|` in `## 2` and `&#124;` in `## 5` `hover_title`, marks timed-out rows `**{badge}** (⏱️ TIMEOUT)` and both `## 0` Angle 1 Scorecard (`report.py:213`) and `## 1` Leaderboard (`report.py:263`) latency cells with ` ({timed_out_runs} ⏱️)` when `timed_out_runs > 0`, and guards `"zero regressions"` (`report.py:234`) on `total_regressions == 0`; HTML adds `.status.timeout` and `.timeout-pill`, appends `.timeout-pill` inside `badges` **after** the Contender fallback when `s["timed_out_runs"] > 0`, shows timeout badge on per-task rows and `⏱️` on latency chart & leaderboard latency cell (`report.py:604`), and renders `{winner_a2['total_regressions']} regression(s)` dynamically in Angle 2 hero callout.
- **Docs & Hygiene (`.gitignore`, `README.md`, `docs/FEATURE-MAP.md`, `docs/references/lessons.md`)**:
  - `.gitignore` appends `bench-tasks/` and `bench-results/`.
  - Keep `README.md`, `docs/FEATURE-MAP.md`, `docs/references/lessons.md`, `adapters.py`, `cli.py`, and `tests/` strictly free of literal Rule 8 legacy tokens (`agent_surfaces.py:61-86`).
  - Keep `README.md` `bench-tasks/...` and `bench-results/...` examples inside fenced code blocks (use `<tasks-dir>/...`, `<output-dir>/...` in inline backticks) and prefix target-repo `.venv` inline backticks with `<worktree>/` or `<target-repo>/` so `check_agents_md.py` passes even when `bench-tasks/`, `bench-results/`, or `.venv/` exists on disk.

---

## 2. File Change Map

| Path | Change Type | Purpose / Description |
| :--- | :--- | :--- |
| `src/swe_ai_bench/adapters.py` | Modify | Add `--output-format json`, `DEFAULT_CLI_BRAIN_PARTS`, `resolve_brain_dirs()`, `uses_antigravity_brain` gating preserving `stream_progress` ticks/heartbeats, transcript-only filtering, `Path` tool summarization, post-exit/reap final scan with `pre_existing_convs` guard returning `transcript_path`, and resilient `reversed(lines)` summary parsing |
| `src/swe_ai_bench/telemetry.py` | Modify | Add 6 `agy` short-slug pricing aliases to `MODEL_PRICING_PER_1M`; support whole-stdout JSON + JSONL, safe `conversation_id` validation, multi-dir + fallback `transcript_path`, per-line error resilience, dotfile-safe `Path` normalization/deduplication with `worktree_path`, boundary-safe precision, and prioritized non-doubling token/turn recovery |
| `src/swe_ai_bench/sandbox.py` | Modify | Add `_ensure_venv_symlink()`, restore `.venv` symlink in `finally:` of `capture_diff_stats()`, and guard both symlink unlink and `git worktree remove` in `__exit__()` with `self._parent_tmp is not None` |
| `src/swe_ai_bench/runner.py` | Modify | Prepend `<worktree>/.venv/bin` to `PATH` and set `VIRTUAL_ENV` in `_run_command_in_worktree()`; pass `transcript_path` and `worktree_path` into `parse_agent_telemetry()` |
| `src/swe_ai_bench/cli.py` | Modify | Update `DEFAULT_MATRIX` to valid `agy` slugs; strictly validate explicit `--matrix` before task loading/mining (exit code `2`); update `monitor --brain-dir` help text and multi-dir `_run_monitor()` non-empty-line `seen_counts` seeding |
| `src/swe_ai_bench/miner.py` | Modify | Emit schema-valid 6-key `meta.json` alongside mined task files in `GitTaskMiner.mine_tasks()` |
| `src/swe_ai_bench/report.py` | Modify | Add `timed_out_runs` aggregation, Markdown/HTML timeout badges and leaderboard latency markers, dynamic Angle 2 regression copy (HTML + Markdown), and Markdown pipe escaping (`## 2` and `## 5`) |
| `tests/test_models_and_telemetry.py` | Modify | Add/update unit tests for 31-key pricing precedence, `resolve_brain_dirs()`, cross-tool brain isolation, `pre_existing_convs` final-scan guard, `--output-format json` + pretty JSON, `conversation_id` traversal guard, timeout transcript recovery, truncated JSONL lines, and dotfile-safe `Path` deduplication/boundary precision |
| `tests/test_sandbox_and_miner.py` | Modify | Add unit/integration tests for `.venv` symlink preservation across `capture_diff_stats()`, safe `__exit__()` teardown (including `_parent_tmp is None`), non-symlink `.venv` safety, and `mine_tasks()` `meta.json` schema/truncation/paragraph extraction |
| `tests/test_runner_and_report.py` | Modify | Update/add tests for `AntigravityAdapter` `--output-format json`, updated `DEFAULT_MATRIX` + `examples/matrix.example.json` validation, fail-fast missing/invalid `--matrix` before mining, multi-dir `monitor` skipping non-transcript dirs + full `seen_counts` seeding, `_run_command_in_worktree()` `.venv/bin` `PATH`/`VIRTUAL_ENV`, report timeout badges + Contender preservation, dynamic Angle 2 regressions, and pipe escaping |
| `.gitignore` | Modify | Ignore `bench-tasks/` and `bench-results/` Quickstart output directories |
| `examples/matrix.example.json` | Modify | Update `antigravity` model slugs to `opus-5.5-high` and `gemini-4-neon-high` |
| `examples/matrix.antigravity.example.json` | Create | Provide ready-to-run Antigravity-only (`agy`) Quickstart comparison matrix (`opus-5.5-high` vs `gemini-4-neon-high`) for environments without `claude`/`codex` installed |
| `README.md` | Modify | Update Installation (`uv`/venv/module run), Quickstart, `DEFAULT_MATRIX`, `examples/matrix.example.json`, `agy --output-format json`, 31-key pricing table, `mine-tasks` `meta.json`, monorepo `.venv`/`test_cmd.txt` guidance, and dual-dir `ANTIGRAVITY_BRAIN_DIR` docs (Rule 8 & `check_agents_md.py` clean) |
| `docs/FEATURE-MAP.md` | Modify | Update Section 3 CLI inventory for `mine-tasks` (`meta.json`), `run` (fail-fast `--matrix`, `.venv` preservation), and `monitor` (multi-dir brain scanning) |
| `docs/references/lessons.md` | Modify | Append post-mortem lesson on live CLI adapter verification (flags, brain discovery, and sandbox `.venv` lifecycle; Rule 8 clean) |
| `docs/INDEX.md` | Modify | Regenerate via `python3 .sdlc/scripts/generate_docs_index.py` |

---

## 3. Micro-Stepped Execution Groups

### Execution Group 1: `AntigravityAdapter`, Multi-Dir Brain Discovery, Telemetry & Pricing (TDD)
- [x] **Step 1.1 (Red)**: Update and add failing tests in `tests/test_models_and_telemetry.py` and `tests/test_runner_and_report.py` covering:
  - `AntigravityAdapter.build_command_and_env()` emitting `--output-format json`.
  - `resolve_brain_dirs()` precedence (explicit > `$ANTIGRAVITY_BRAIN_DIR` > `[CLI_BRAIN, IDE_BRAIN]`) while preserving `resolve_brain_dir()`.
  - `summarize_brain_conversations()` scanning multiple brain dirs, skipping directories without transcript files (e.g. `tempmediaStorage`), tolerating truncated trailing JSONL lines, and returning `conv_dir`.
  - `_summarize_tool_call()` reading `args`/`arguments` (including JSON strings and malformed JSON fallback), handling `"Path"` with surrounding quotes and whitespace stripped before `Path.name`.
  - `BaseToolAdapter.execute()` cross-tool isolation (`ClaudeCodeAdapter` / `CommandTemplateAdapter` do not scan Antigravity brain dirs when `brain_dir is None`, while keeping `stream_progress` ticks), `FileNotFoundError` returning `"transcript_path": None`, final scan ignoring pre-existing conversations (`mtime >= wall_start - 1.0` when `brain_dir is None`), and timed-out `AntigravityAdapter` returning active `transcript_path` (including with `stream_progress=False`).
  - `MODEL_PRICING_PER_1M` exact 31-key order and rates (`opus-5.5-high` > `gemini-4-neon-high`, `sonnet-5.5-high`, `haiku-5.5-low`, preserving `claude-opus-4-6` and `gpt-5.2-pro`).
  - `parse_agent_telemetry()` compact & pretty-printed whole-stdout JSON without double-counting, `conversation_id` traversal rejection, timeout fallback via `transcript_path` with truncated trailing line (before regex/heuristic fallback), dotfile-safe `"Path"` normalization/deduplication with `worktree_path` (preserving `.gitignore`, dropping empty `"/wt/"`), path-separator boundary matching (`oauth.py` does not match `auth.py`), and lowercase patch-failure detection.
  Verify new tests fail before editing production code.
- [x] **Step 1.2 (Green)**: Implement the pinned changes in `src/swe_ai_bench/adapters.py` and `src/swe_ai_bench/telemetry.py`. Verify all unit tests pass.
- [x] **Step 1.3 (Refactor & Verify)**: Clean up helper functions and typing annotations, confirm zero Rule 8 legacy tokens, and run `make verify`.

### Execution Group 2: Sandbox `.venv` Preservation, Runner Wiring & Fail-Fast CLI / Monitor (TDD)
- [x] **Step 2.1 (Red)**: Add/update failing tests in `tests/test_sandbox_and_miner.py` and `tests/test_runner_and_report.py` covering:
  - `WorktreeSandbox.capture_diff_stats()` excluding `.venv` symlink from diff stats while restoring `<worktree>/.venv` immediately afterward, leaving target `<repo>/.venv` intact on `__exit__()`, not touching non-symlink `.venv` dirs, and guarding both symlink unlink and `git worktree remove` when `_parent_tmp is None`.
  - `BenchmarkOrchestrator._run_command_in_worktree()` prepending `<worktree>/.venv/bin` to `PATH` (both populated and empty `PATH`) and setting `VIRTUAL_ENV`, while leaving `PATH`/`VIRTUAL_ENV` untouched when `.venv/bin` does not exist; `evaluate_single_run()` forwarding `transcript_path` and `worktree_path` to `parse_agent_telemetry()`.
  - `cli.py` `DEFAULT_MATRIX` slugs (`opus-5.5-high`, `gemini-4-neon-high`, `claude-opus-5-5`) AND `examples/matrix.example.json` validated through `_load_matrix_file()` (Scenario 1.1), updated `monitor --brain-dir` help text, fail-fast exit code `2` on missing or invalid `--matrix` (unknown keys, whitespace strings, `env: null`, empty list, malformed JSON) **before** `TaskLoader`/`GitTaskMiner` runs, and `_run_monitor()` multi-dir scanning + non-empty-line `seen_counts` seeding across all existing conversations beyond `limit`.
  Verify new tests fail before editing production code.
- [x] **Step 2.2 (Green)**: Implement the pinned changes in `src/swe_ai_bench/sandbox.py`, `src/swe_ai_bench/runner.py`, `src/swe_ai_bench/cli.py`, and `examples/matrix.example.json`. Verify all unit/integration tests pass.
- [x] **Step 2.3 (Refactor & Verify)**: Verify Ruff/mypy cleanliness and run `make verify`.

### Execution Group 3: Task Miner `meta.json` & Report Timeout Badges / Regression Copy (TDD)
- [x] **Step 3.1 (Red)**: Add failing tests in `tests/test_sandbox_and_miner.py` and `tests/test_runner_and_report.py` covering:
  - `GitTaskMiner.mine_tasks()` writing valid 6-key `meta.json` (`short_id`, 120-char title truncation `[:117]+"..."`, multi-line first-paragraph summary extraction `<=240` `[:237]+"..."`, empty-subject fallback, `criteria`/`files` templates, and `load_task_catalog()` integration).
  - `generate_reports()` rendering timeout indicators in `report.md` (per-task `TIMEOUT`, `## 0` Angle 1 Scorecard & `## 1` Leaderboard latency timeout count) and `report.html` (per-task `.status.timeout`, latency chart & leaderboard `⏱️`, scorecard `.timeout-pill` appended after `⚖️ Contender` when `timed_out_runs > 0` and omitted when `0`) while preserving `pass_at_1=True` timeout-pass counts.
  - Dynamic Angle 2 regression count in both HTML hero callout (`2 regressions` vs `1 regression`) and Markdown Angle 2 verdict (not claiming `"zero regressions"` when `total_regressions > 0`).
  - Pipe escaping in Markdown `## 2` Task Catalog (`\|`) and `## 5` Per-Task `hover_title` (`&#124;`).
  Verify new tests fail before editing production code.
- [x] **Step 3.2 (Green)**: Implement the pinned changes in `src/swe_ai_bench/miner.py` and `src/swe_ai_bench/report.py`. Verify all tests pass.
- [x] **Step 3.3 (Refactor & Verify)**: Run `make verify` and confirm zero regressions.

### Execution Group 4: Quickstart Docs, `.gitignore`, Lessons & Final Verification
- [x] **Step 4.1**: Update `.gitignore` (`bench-tasks/`, `bench-results/`), `README.md`, `docs/FEATURE-MAP.md`, and `docs/references/lessons.md`, and regenerate `docs/INDEX.md`.
- [x] **Step 4.2**: Execute the README Quickstart smoke workflow outputting strictly to `bench-tasks/` and `bench-results/` (using a deterministic self-contained `/tmp` Git repo with a `.venv` or an operator-provided local Git repository when live `agy` CLI is available on the workstation), verifying `mine-tasks` (`meta.json`), `run`, `report --tasks-dir bench-tasks`, `monitor --no-follow`, and confirming `git status --short` ignores `bench-tasks/` and `bench-results/` cleanly.
- [x] **Step 4.3 (Final Gate)**: Run full verification gates after all edits and Quickstart verification: `make verify`, `make eval`, `python3 .sdlc/scripts/check_docs_chain.py --require-plan-for-code --base main`, `python3 .sdlc/scripts/agent_surfaces.py check`, and `python3 .sdlc/scripts/check_agents_md.py`.

### Execution Group 5: Ship (Stage 5, `pr-review` only)
- [x] **Ship**: `pr-review` ticks this box and, in the same edit, sets `status: shipped` and `shipped: <sha>` (the implementation commit) on the feature branch before the merge. The engineer never ticks it.

---

## 4. Risk Matrix & Mitigations

| Risk | Severity | Mitigation Strategy |
| :--- | :--- | :--- |
| `agent_surfaces.py` Rule 8 fails on literal legacy dot-dir slash token in `README.md`, `docs/FEATURE-MAP.md`, `docs/references/lessons.md`, `adapters.py`, or `tests/` | High | Construct brain tuple parts as `("." + "gemini", ...)` in code/tests and keep `README.md`, `docs/FEATURE-MAP.md`, `docs/references/lessons.md`, and `cli.py` help text free of literal Rule 8 tokens; verify via `make verify` after every group |
| `check_agents_md.py` fails on bare `.venv/...`, `bench-tasks/...`, or `bench-results/...` inline backticks in `README.md` once those dirs exist on disk | Medium | Prefix target-repo `.venv` inline backticks with `<worktree>/` or `<target-repo>/` and keep `bench-tasks/`/`bench-results/` paths inside fenced code blocks (use `<tasks-dir>/`, `<output-dir>/` in inline backticks) |
| `WorktreeSandbox.__exit__()` touches CWD `.venv` or executes `git worktree remove --force .` if `__enter__()` raises before worktree creation | High | Guard both `.venv` symlink unlink and `git worktree remove` strictly inside `if self._parent_tmp is not None:` and cover with a dedicated unit test |
| Post-exit final brain scan attaches previous run's transcript (finished <1s earlier) to a newly started run | High | Enforce `(brain_dir is not None or str(child.resolve()) not in pre_existing_convs)` in the post-exit scan and verify via unit test |
| Double-counting tokens when both stdout JSON `usage` and linked transcript contain token counts | High | Parse whole-stdout JSON once (skipping `stdout` lines in JSONL loop) and apply transcript token sums only when `prompt_tokens == 0` / `completion_tokens == 0` before regex/heuristic fallbacks; test both normal and timed-out paths |
| Existing unit tests break due to updated `DEFAULT_MATRIX`, `AntigravityAdapter` flags, or `MODEL_PRICING_PER_1M` keys | Medium | Update contract assertions intentionally in Red steps alongside additive regression tests; never weaken coverage |

---

## 5. Proof of Correctness & Harness

- [x] **Full Gate**: `make verify` exits `0` (docs chain, index, `check_agents_md.py`, `agent_surfaces.py`, Ruff/syntax, unit/integration suite, TODO gate).
- [x] **Eval Suite**: `make eval` exits `0`.
- [x] **Branch Docs Chain**: `python3 .sdlc/scripts/check_docs_chain.py --require-plan-for-code --base main` exits `0`.
- [x] **Test Coverage**: All existing 23 tests plus new regression tests across `tests/test_models_and_telemetry.py`, `tests/test_sandbox_and_miner.py`, and `tests/test_runner_and_report.py` pass with zero skips or warnings.
- [x] **Quickstart Proof**: End-to-end `mine-tasks` → `run` → `report` → `monitor --no-follow` outputting to `bench-tasks/` and `bench-results/` produces `meta.json`-backed report metadata, accurate non-fallback telemetry, and clean `git status --short` (both dirs ignored).
- [x] **Zero Anti-Shortcuts**: Zero `TODO`/`FIXME` stubs, zero fake mocks in production paths, zero workstation paths or private repo identifiers in tracked files.
