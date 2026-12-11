---
slug: prompt-quality-synthesis-and-readiness
kind: plan
status: shipped
shipped: c02f9cc
approved_by: "@cc4i"
approved_on: 2026-12-11
parent: docs/specs/2026-12-11-prompt-quality-synthesis-and-readiness-design.md
---

# Plan: Prompt Quality Synthesis and Readiness

**Linked Spec**: [`2026-12-11-prompt-quality-synthesis-and-readiness-design.md`](../specs/2026-12-11-prompt-quality-synthesis-and-readiness-design.md)  
**Author**: @cc4i (with Plan Author)  
**Date**: 2026-12-11  

---

## 1. Scope & Strategy

- **Objective**: Implement the pure-stdlib v1.5.0 Hybrid 3-Layer Prompt Quality Pipeline across `swe-ai-bench`: Layer 1 offline deterministic contract extraction (`miner.py`), Layer 3 readiness tiering and pre-run guards (`models.py`, `miner.py`, `runner.py`, `cli.py`), and Layer 2 standalone filesystem-isolated issue-style prompt refinement with automated anti-leakage and contract-coverage verification (`refiner.py`, `cli.py`), with zero new dependencies and zero changes to `BenchmarkRunRecord` or `results.jsonl`.
- **Strategy**: Strict behavioral TDD (`Red -> Green -> Refactor` ending with `make verify` after every build group) structured into 4 build/documentation groups with clean file boundaries so Layer 1+3 (`miner.py`, `models.py`, `runner.py`, `tests/test_prompt_quality.py`, legacy `meta.json` key-set updates) and Layer 2 core (`src/swe_ai_bench/refiner.py`, `tests/test_prompt_refiner.py`) can develop without file collisions before final `cli.py` integration, followed by Group 5 (`Ship`, Stage 5 `pr-review` only).
- **Estimated Execution Groups**: 4 TDD build/documentation groups + Group 5 (`Ship`).

### Affected Callers & Blast Radius

Verified via direct symbol scan across `src/swe_ai_bench/`, `tests/`, and `evals/`:

- `src/swe_ai_bench/models.py`: `TaskSpec` gains two trailing defaulted fields (`prompt_quality: str = "unknown"`, `prompt_gaps: list[str] = field(default_factory=list)`). Existing callers in `miner.py`, `runner.py`, `tests/test_matrix_hardening.py`, `tests/test_models_and_telemetry.py`, and `tests/test_runner_and_report.py` require **zero changes**.
- `src/swe_ai_bench/adapters.py`: Reused read-only via `create_adapter(MatrixEntry(...))`, `_resolve_transcript_file()`, and `resolve_brain_dirs()`. **Zero changes to `adapters.py`.**
- `src/swe_ai_bench/telemetry.py`: Reused read-only via `_is_safe_conversation_id()` (imported by `refiner.py`). **Zero changes to `telemetry.py`.**
- `src/swe_ai_bench/report.py`: Reused read-only via `_atomic_write_text()` (imported by `refiner.py`); `load_task_catalog()` ignores additive `meta.json` keys cleanly. **Zero changes to `report.py`.**
- `src/swe_ai_bench/miner.py`:
  - `_extract_expected_interfaces()` preserves its exact signature and `list[str]` return type by delegating to new `_extract_expected_interfaces_with_docs() -> list[tuple[str, str]]`.
  - `_build_mined_meta()` adds 4 trailing keyword-only defaulted parameters (`prompt_quality="ready"`, `prompt_gaps=None`, `prompt_source="mined"`, `prompt_synthesizer=None`); existing 6-positional-arg callers in `tests/test_sandbox_and_miner.py:328-341` stay green.
  - `MineConfig` and `MinedCandidateSummary` add trailing defaulted fields only (`require_ready=False`, `prompt_quality="ready"`, `prompt_gaps=()`).
  - `REJECTION_REASON_KEYS` appends `"prompt_not_ready"` (zero existing tests assert exact key-set equality on `REJECTION_REASON_KEYS`).
- `src/swe_ai_bench/runner.py`: `BenchmarkOrchestrator.__init__()` adds trailing defaulted `strict_tasks: bool = False`. Existing callers require **zero changes**.
- `src/swe_ai_bench/cli.py`: Adds `--require-ready` to `mine-tasks`, `Quality` column to `_format_mining_summary()`, `--strict-tasks` + single `[Warning]` emission point to `run`, and the new `refine-tasks` subcommand.
- **Exact Legacy Test Migrations (2 exact key-set assertions only)**:
  - `tests/test_miner_representative.py` lines `772-789` (`test_category_and_difficulty_grading_in_meta_json`): update expected `set(raw.keys())` from 10 keys to the 14-key v1.5.0 schema (`+ {"prompt_quality", "prompt_gaps", "prompt_source", "prompt_synthesizer"}`). Preserve all other tests verbatim, including `test_a1_interface_hint_requires_params_mentioned_and_stat_lines_are_stripped` (lines `100-181`), `test_prompt_hints_trailer_stripping_empty_body_and_interface_extraction` (lines `604-720`), `test_regression_binary_literal_ast_errors_multilang_interfaces_and_infer_cmd_branches` (lines `1388-1522`, Java block `1474-1496` where `public static final int MAX_ITEMS` strips `= 999`), and `test_a2_go_verbose_merge_dedup_and_zero_body_sparse` (lines `1524-1631`).
  - `tests/test_sandbox_and_miner.py` lines `284-311` (`test_git_task_miner_writes_meta_json_with_truncation_and_first_paragraph`): update `expected_meta_keys` from 10 keys to the 14-key v1.5.0 schema; preserve lines `320-342` unchanged.

### Zero-Decision Technical Pins

Every helper signature, regex, schema key, isolation invariant, and exit code is pinned below with zero unresolved choices:

1. **Layer 1 Enclosing Merge / PR Body Harvest (`src/swe_ai_bench/miner.py`)**:
   - `_derive_tip_ref(rev_range: str | None) -> str` (**Create**): returns `rev_range.rsplit("..", 1)[1].strip()` when `rev_range` contains `".."` with non-empty right-hand side; returns `rev_range.strip()` when `rev_range` is a non-empty single ref; otherwise returns `"HEAD"`.
   - `_MERGE_BOILERPLATE_LINE_RE`: `re.compile(r"^(?:Merge pull request #\d+ from .*|Merge branch '.*' into .*|See merge request .*)$", re.IGNORECASE)`.
   - `_harvest_enclosing_merge_body(repo_path: Path, commit_sha: str, git_env: dict[str, str], tip_ref: str = "HEAD") -> str` (**Create**):
     - Runs `git -c core.quotepath=false rev-list --ancestry-path --merges <commit_sha>..<tip_ref>` (`check=False`) and `git -c core.quotepath=false rev-list --first-parent --merges <commit_sha>..<tip_ref>` (`check=False`); requires `returncode == 0` on both commands before intersecting (returns `""` otherwise).
     - Intersects preserving order (`common = [m for m in ancestry if m in fp_set]`); returns `""` if `common` is empty.
     - Selects earliest merge `m_sha = common[-1]`.
     - Verifies `commit_sha` is strictly NOT an ancestor of `m_sha^1` via `git -c core.quotepath=false merge-base --is-ancestor <commit_sha> <m_sha>^1` (`check=False`); fails closed by returning `""` whenever `returncode != 1` (rejecting both `0` direct-to-main commits and `128`/errors on shallow clones or missing parents).
     - Fetches `m_sha`'s body via `git -c core.quotepath=false log -1 --format=%b <m_sha>` (`check=False`, returning `""` if `returncode != 0`), strips lines matching `_MERGE_BOILERPLATE_LINE_RE`, then runs `_strip_verification_stat_lines(_strip_git_trailers(...))`.
   - Called inside `GitTaskMiner._evaluate_commit_static()` ONLY when `not stripped_body` and `len(parents_str.split()) == 1`. When non-empty, sets `stripped_body = harvested` and `prompt_source = "mined_with_merge_pr"` (and skips `"sparse_commit_message"` warning); otherwise `prompt_source = "mined"`.

2. **Layer 1 Expanded Public Contracts, Doc-Comments & Parameter-Aware Suppression (`src/swe_ai_bench/miner.py`)**:
   - `_EXPECTED_INTERFACE_CAP = 25` (raised from `15`).
   - `_DOC_COMMENT_MAX_LEN = 140`.
   - `_NON_PY_IGNORED_PARAM_TOKENS: frozenset[str]`: primitives (`string`, `int`, `int8`, `int16`, `int32`, `int64`, `uint`, `uint8`, `uint16`, `uint32`, `uint64`, `uintptr`, `bool`, `boolean`, `float`, `float32`, `float64`, `byte`, `rune`, `error`, `any`, `void`, `number`, `str`, `usize`, `isize`, `i8`, `i16`, `i32`, `i64`, `u8`, `u16`, `u32`, `u64`, `f32`, `f64`, `char`, `double`, `long`, `short`, `object`, `unknown`, `never`, `null`, `nil`, `undefined`, `true`, `false`, `context`, `Context`, `T`, `K`, `V`, `E`, `R`) plus receiver/modifier keywords (`self`, `cls`, `mut`, `this`, `readonly`, `public`, `private`, `protected`, `in`, `out`, `ref`, `const`, `final`, `var`, `val`, `func`, `fn`, `type`, `struct`, `interface`, `chan`, `map`).
   - `_extract_balanced_parens(text: str, open_idx: int) -> tuple[str, int] | None` (**Create**): scans from `open_idx` (`text[open_idx] == "("`) respecting single/double/backtick string literals and nested `(...)` depth; returns `(inner_text, close_idx)` or `None`.
   - `_non_py_signature_fully_mentioned(sig: str, name: str, commit_text: str, mentioned_idents: set[str], enclosing_type: str | None = None) -> bool` (**Create**):
     - Returns `False` if `name not in mentioned_idents`.
     - If `enclosing_type is not None`: returns `enclosing_type in mentioned_idents and name in mentioned_idents`.
     - Detects callables: locates `name` in `sig`; if followed by optional generic brackets `<...>` / `[...]` and `"("`, extracts balanced parameter list via `_extract_balanced_parens()` (after skipping any Go receiver `func (r *Recv)`), strips any nested balanced `(...)` sub-expressions inside parameter segments (handling Go function-typed parameters such as `fn func(T) U`), extracts `_IDENT_RE` identifiers, and filters out `_NON_PY_IGNORED_PARAM_TOKENS`. If `>= 1` param identifiers remain, returns `all(p in mentioned_idents for p in param_idents)`; if `0` remain, returns `f"{name}(" in commit_text`.
     - Non-callables (constants, enums, top-level types): returns `True` (since `name in mentioned_idents`).
   - `_format_concise_doc(raw_comment: str) -> str` (**Create**): strips comment prefixes (`///`, `//`, `/*`, `*/`, `*`, `#`), collapses whitespace to single spaces, skips directives (`go:`, `nolint`, `eslint-`, `@ts-`, `noqa`, `type: ignore`, `pragma:`, `pyright:`) and deferred task-tracking comment markers, extracts the first sentence (up to `". "` or end), and truncates cleanly to `<= 140` chars (`[:137] + "..."`).
   - Python AST (`_collect_py_public_symbols` updated): returns `(top_level: dict[str, tuple[str, str]], class_members: dict[tuple[str, str], tuple[str, str]])` mapping symbol keys to `(signature, concise_doc)`. Collects:
     - Top-level `def`/`async def` and `class` (with single-sentence `ast.get_docstring(node)`).
     - Top-level public `ALL_CAPS` constants (`^[A-Z][A-Z0-9_]{1,}$`) from `ast.AnnAssign` (`NAME: <annotation>`) and `ast.Assign` (`NAME`, zero RHS values).
     - Public class methods (`class Cls: def method(...)`), public annotated class fields (`ast.AnnAssign`, `class Cls: field: <annotation>`), and public `Enum`/`IntEnum`/`StrEnum`/`Flag` class members (`ast.Assign`, `class Cls: MEMBER`).
     - In `_extract_expected_interfaces_with_docs()`, extract class methods for modified existing classes (`cls_name in old_top`, preserving existing behavior) AND extract class fields (`ast.AnnAssign`) and `Enum`/`Flag` members for **both newly added classes (`cls_name not in old_top`) and modified existing classes (`cls_name in old_top`)** whenever `member_name in test_idents` and NOT (`cls_name in mentioned_idents and member_name in mentioned_idents`) (matching non-Python struct field suppression so common field names like `status`/`timeout` are not suppressed without `cls_name`).
   - Non-Python extraction (`_extract_expected_interfaces_with_docs` + `_NON_PY_DECL_PATTERNS` extended, preserving `_NON_PY_DECL_PATTERNS: tuple[re.Pattern[str], ...]` with named capture groups `name`/`type_name`/`method_name` so `refiner.py` reuses it directly):
     - Go: exported `func` / method, `type <Name> ...`, single-line `const`/`var <Name> ...`, grouped `const (` / `var (` entries formatted `const <Name> <Type>` or `const <Name>` (RHS stripped via `_truncate_signature_header()`), and exported struct fields inside `type <StructName> struct { ... }` formatted `type <StructName> struct: <Field> <Type>` + optional `` `<tag>` ``.
     - TS/JS: `export [default] [async] (function|class|interface|type|const|enum|let|var) <Name>`, `export const enum <Name>`, plus exported `interface`/`type` properties formatted `interface <Name>: <prop>: <Type>` (preserving `readonly`/`?`, stripping trailing `;`).
     - Rust: `pub[(...)] [async] (fn|struct|enum|trait|const|static|type) <Name>`, plus `pub struct` fields formatted `pub struct <Name>: pub <field>: <Type>`.
     - Java/Kotlin/C#: existing public types/methods plus `public static final <Type> <NAME>` constants (RHS stripped).
     - Leading doc-comments extracted from `_git_show_file(repo_path, commit_sha, path, git_env)` (immediately preceding contiguous comment lines with zero blank lines); if `_git_show_file()` returns `None` or raises `(subprocess.SubprocessError, OSError)`, gracefully falls back to `src_diff`-only top-level declaration parsing with `doc == ""`.
   - `_extract_expected_interfaces_with_docs(...) -> list[tuple[str, str]]` (**Create**) and `_extract_expected_interfaces(...) -> list[str]` (**Modify** wrapper returning `[sig for sig, _ in _extract_expected_interfaces_with_docs(...)]`).
   - `_build_prompt_text(..., expected_interfaces: list[str] | list[tuple[str, str]], expected_cli_flags: list[str] | None = None)` (**Modify**): renders each interface as `` - `<sig>` `` (when `doc == ""`) or `` - `<sig>`: <doc> `` (when `doc != ""`), and appends `## Expected CLI Flags` listing `` - `--flag` `` immediately after `## Expected Interface` (or scope) whenever `expected_cli_flags` is non-empty.

3. **Layer 1 & 3 CLI Flags, High-Signal Literals & Readiness Assessment (`src/swe_ai_bench/miner.py`, `models.py`, `runner.py`, `cli.py`)**:
   - `_CLI_FLAG_RE = re.compile(r"(?<![A-Za-z0-9_-])--[a-z][a-z0-9-]*[a-z0-9](?:=(?:true|false))?(?![A-Za-z0-9_-])")`.
   - `_TEST_DIAGNOSTIC_LINE_RE = re.compile(r"\b(?:t\.(?:Fatal|Fatalf|Error|Errorf|Log|Logf)|pytest\.fail|self\.fail|assert\.Fail|fail\s*\()")`.
   - `_TEST_DECL_LINE_RE = re.compile(r"^\s*(?:async\s+)?(?:def\s+test_|func\s+Test|t\.Run\s*\(|(?:it|test|describe)\s*\(|import\b|from\s+\S+\s+import\b|package\s+\w+)")`.
   - `_ASSERTION_CONTEXT_RE = re.compile(r"(?:\bassert\w*|\bEqual\w*|\bContains\b|\bMatch\w*|\bexpect\s*\(|\btoBe\b|\btoEqual\b|\btoContain\b|\.Error\s*\(\)|strings\.Contains|strings\.EqualFold|==|!=|\s+in\s+)")`.
   - `_VERSION_LITERAL_RE = re.compile(r"\bv\d+\.\d+(?:\.\d+)?(?:-[A-Za-z0-9._-]+)?\b")`.
   - `_cli_flag_mentioned(flag: str, text: str) -> bool` (**Create** in `miner.py`): returns `re.search(rf"(?<![A-Za-z0-9_-]){re.escape(flag)}(?![A-Za-z0-9_-])", text) is not None`.
   - `_extract_test_cli_flags(test_code_diff: str) -> list[str]` (**Create**): scans added (`+`, not `+++`) non-comment, non-diagnostic lines of `test_code_diff` with `_CLI_FLAG_RE`, returns deduplicated first-seen list capped at `10`. In `_evaluate_commit_static()`, filter `missing_cli_flags = [f for f in test_cli_flags if not _cli_flag_mentioned(f, commit_text)]` before passing `expected_cli_flags=missing_cli_flags` to `_build_prompt_text()` (so flags already in `commit_text` are not duplicated under `## Expected CLI Flags`), while passing full `test_cli_flags` to `_assess_prompt_readiness()` on the rendered `prompt_text`.
   - `_extract_test_contract_literals(test_code_diff: str) -> list[str]` (**Create**): scans added (`+`, not `+++`) non-comment lines excluding `_TEST_DECL_LINE_RE` and `_TEST_DIAGNOSTIC_LINE_RE` that match `_ASSERTION_CONTEXT_RE`; extracts quoted strings (`"..."` / `'...'`) matching either `_VERSION_LITERAL_RE` or multi-word behavioral phrases (`6 <= len <= 80`, `>= 2` space-separated alphabetic words with `>= 1` word length `>= 3`, excluding format tokens `%s`/`%v`/`%d`/`%w`/`%q`/`%+v`/`{}`/`{0}`, URLs `http://`/`https://`, and file paths with `./` or `/<name>.<ext>`). Returns deduplicated first-seen list capped at `15`.
   - `_assess_prompt_readiness(prompt_text: str, warnings: list[str], test_cli_flags: list[str], test_contract_literals: list[str]) -> tuple[str, list[str]]` (**Create**): builds `gaps` (`"sparse_commit_message: commit and enclosing merge have no descriptive body"`, `"missing_cli_flag: <flag>"` via `_cli_flag_mentioned()`, `"missing_test_literal: <lit>"` via case-insensitive substring check for phrases / exact check for version strings), caps at `10`, returns `("ready", [])` when empty else `("needs_review", gaps[:10])`.
   - `TaskSpec` (`src/swe_ai_bench/models.py`): add `prompt_quality: str = "unknown"` and `prompt_gaps: list[str] = field(default_factory=list)`.
   - `TaskLoader.load_tasks()` (`src/swe_ai_bench/miner.py`): reads `<task_dir>/meta.json` if present and valid JSON dict, sets `prompt_quality` (`"ready"` or `"needs_review"`, else `"unknown"`) and `prompt_gaps` (`[str(x) for x in raw]` if list else `[]`).
   - `_CandidateRecord` (`miner.py:340`) adds `prompt_quality: str = "ready"`, `prompt_gaps: list[str] = field(default_factory=list)`, and `prompt_source: str = "mined"`. `GitTaskMiner._evaluate_commit_static()` enforces `if config.require_ready and prompt_quality != "ready": rejection_counts["prompt_not_ready"] += 1; return None`; `GitTaskMiner.mine_tasks_with_summary()` writes 14-key `meta.json` via `_build_mined_meta()` and populates `prompt_quality=rec.prompt_quality` and `prompt_gaps=list(rec.prompt_gaps)` on every returned `TaskSpec` and `MinedCandidateSummary`.
   - `assess_suite_readiness(tasks: list[TaskSpec]) -> list[tuple[str, list[str]]]` and `format_readiness_warning(needs_review: list[tuple[str, list[str]]], tasks_dir: Path | None = None) -> str` (**Create** in `src/swe_ai_bench/miner.py`, imported by `runner.py` and `cli.py`).
   - `BenchmarkOrchestrator.__init__(..., strict_tasks: bool = False)` (`src/swe_ai_bench/runner.py`): when `strict_tasks=True` and `assess_suite_readiness(tasks)` is non-empty, raises `ValueError(format_readiness_warning(needs_review, tasks_dir))` immediately in `__init__`; never prints non-strict warnings.
   - `cli.py`: `run` adds `--strict-tasks`; after loading/auto-mining `tasks`, calls `assess_suite_readiness(tasks)`: if `args.strict_tasks` and non-empty (or `BenchmarkOrchestrator(...)` raises `ValueError`), prints `f"Error: {msg}"` to `sys.stderr` and returns `2`; if not `args.strict_tasks` and non-empty, prints `f"[Warning] {msg}"` once to `sys.stderr` and proceeds. `mine-tasks` adds `--require-ready`; `_format_mining_summary()` header updates to `Task ID | SHA | Category | Difficulty | Files/LOC | Verified | Quality | Warnings` inserting `{item.prompt_quality}` between `{item.verified}` and `{warn_str}`.

4. **Layer 2 Isolated Prompt Refiner & Verification Gate (`src/swe_ai_bench/refiner.py` & `cli.py`)**:
   - **Shared cross-module imports in `refiner.py`** (pinned so parallel workers never diverge):
     - From `swe_ai_bench.adapters`: `create_adapter`, `_resolve_transcript_file`, `resolve_brain_dirs`.
     - From `swe_ai_bench.models`: `MatrixEntry`.
     - From `swe_ai_bench.report`: `_atomic_write_text`.
     - From `swe_ai_bench.telemetry`: `_is_safe_conversation_id`.
     - From `swe_ai_bench.miner`: `classify_changed_path`, `_extract_files_from_diff`, `_truncate_signature_header`, `_extract_test_cli_flags`, `_extract_test_contract_literals`, `_cli_flag_mentioned`, `_format_concise_doc`, `_IDENT_RE`, `_VERSION_LITERAL_RE`, `_EXPECTED_INTERFACE_CAP`, `_NON_PY_DECL_PATTERNS`.
   - Constants & Dataclasses: `REQUIRED_PROMPT_SECTIONS` (6 exact level-2 headings), `_CODE_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|[0-9]+|[{}()\[\];:=<>!+\-*/.,&|]+")` (**Create**), `RefineConfig`, `GateResult`, `TaskRefineResult`, `RefineSummary` matching Spec §3.3 verbatim.
   - `validate_refine_config(config: RefineConfig, tasks_dir: Path) -> list[Path]`: validates `tasks_dir` exists & is dir; `1 <= timeout_seconds <= 86400`; `0 <= max_retries <= 3`; mutually exclusive `command_template` / `argv`; non-empty `model` (`1..128` chars) when `not config.dry_run`; ALWAYS validates `create_adapter(MatrixEntry(tool=config.tool, model=config.model or "dry-run", command_template=config.command_template, argv=config.argv, env=dict(config.env)))` even under `--dry-run`; validates every requested `task_id` has no `/`, `\`, `..`, or `\x00`, resolves strictly inside `tasks_dir.resolve()`, and contains `prompt.md`.
   - `filter_test_code_diff(test_diff: str) -> str`: splits unified diff per `diff --git` section and keeps only file hunks where `classify_changed_path(path) == "test_code"` so `test_support` fixtures never pollute `required_flags` / `required_literals`.
   - `extract_public_contracts_from_diff(gt_diff: str, test_diff: str) -> tuple[list[str], list[str]]`: parses added exported declaration headers + leading single-sentence doc-comments from `gt_diff` (Python + Go + TS/JS + Rust + Java/Kotlin/C#, stripping all RHS/bodies via `_truncate_signature_header()`, zero private symbols) cross-referenced with `test_code_diff` identifiers; returns `(sigs_with_docs, symbol_names)`.
   - `extract_private_symbols_from_diff(gt_diff: str, baseline_prompt: str, test_diff: str) -> set[str]`: extracts newly added private/unexported symbols from `gt_diff`: Python leading `_` (`len(sym) >= 4`, excluding `__dunder__` matching `^__.*__$`); Go lowercase top-level declarations (`func`/`type`/`const`/`var`) AND unexported receiver methods (`func (r *T) helperName(`) plus TS/JS/Rust/Java non-exported/private declarations of length `>= 5` with `camelCase` or `snake_case` shape (`re.search(r"[A-Z]|_", sym)`), excluding `main`/`init`; subtracts all identifiers present in `baseline_prompt` or `test_diff`.
   - `extract_gt_body_shingles(gt_diff: str, test_diff: str, baseline_prompt: str = "", shingle_size: int = 6) -> set[tuple[str, ...]]`: extracts added function-body lines from `gt_diff` (excluding declaration headers, imports, comments), tokenizes case-sensitively via `_CODE_TOKEN_RE`, collects contiguous `shingle_size`-tuples containing `>= 3` code tokens (identifiers matching `[A-Za-z_][A-Za-z0-9_]*` or operators/delimiters `[{}()\[\];:=<>!+\-*/&|]+`, excluding bare `,`/`.` punctuation), and subtracts all shingles appearing in `test_diff` or `baseline_prompt`.
   - `build_refinement_prompt(*, baseline_prompt: str, meta: dict[str, Any], target_dirs: list[str], test_code_diff: str, public_contracts: list[str], required_flags: list[str], required_literals: list[str], prior_violations: tuple[str, ...] = ()) -> str` (**Create**): derives `target_dirs` solely from unique parent directories of `source_code` files in `gt_diff` (or `meta.get("files")` fallback; zero test paths, zero `gt_diff` bodies), assembles structured instructions requiring ONLY the 6-section Markdown document matching `REQUIRED_PROMPT_SECTIONS` with strict anti-leakage directives, and appends `## Previous Draft Validation Feedback` listing `prior_violations` on retry attempts (`attempt > 1`).
   - `extract_synthesized_markdown(stdout: str, transcript_path: str | Path | None = None) -> str`: 4-step deterministic extraction: (1) single JSON object priority keys (`result`, `response`, `content`, `text`, `output`, `message`, including nested `message.content` text-block arrays; if empty and safe `conversation_id` present via `_is_safe_conversation_id()`, resolve transcript via `resolve_brain_dirs()` + `_resolve_transcript_file()`); (2) JSONL stream selecting the **last** non-reasoning assistant/agent payload (skipping `item.type == "reasoning"` and reasoning/thinking events, preferring `item.type == "agent_message"` / `PLANNER_RESPONSE` / `assistant` / `result`); (3) final `PLANNER_RESPONSE` `"content"` from resolved `conversation_id` transcript or `transcript_path`; (4) plain-text `stdout.strip()` when stdout is not JSON/JSONL; unwrap single outer Markdown fence if present and normalize trailing `\n`.
   - `verify_synthesized_prompt(draft, *, test_diff, gt_diff, baseline_prompt, required_symbols, required_flags, required_literals) -> GateResult`:
     - Anti-Leakage: blocks test file paths/basenames from `test_diff` + generic test-filename regexes; blocks test function names from `test_diff` (`func Test...`, `func Benchmark...`, `def test_...`, `class Test...`); blocks `extract_private_symbols_from_diff()` word-boundary matches; blocks `extract_gt_body_shingles(..., baseline_prompt=baseline_prompt)` overlaps; blocks workstation home-directory path prefixes (POSIX/Windows user home directories) and `.git/` paths.
     - Structure: `200 <= len(draft) <= 24000`, contains `# ` H1 title, contains all 6 `REQUIRED_PROMPT_SECTIONS` exact headings, each section body `>= 10` non-whitespace chars.
     - Contract Coverage: every symbol in `required_symbols` (word-boundary), every flag in `required_flags` (`_cli_flag_mentioned`), every literal in `required_literals` (exact for version strings, case-insensitive substring for phrases).
   - `TaskPromptRefiner` (**Create** class, zero-arg `__init__(self) -> None` with instance method `refine_tasks(self, tasks_dir: Path, config: RefineConfig) -> RefineSummary`, invoked from `cli.py` as `TaskPromptRefiner().refine_tasks(args.tasks_dir, cfg)`):
     - Resolves `test_patch.diff` with `eval_patch.diff` fallback (or `""`), `ground_truth.diff` (or `""`), missing `meta.json` (`{}` -> skipped under `--only-needs-review`, writes minimal 4-key `meta.json` on pass), and corrupt/non-object `meta.json` (records `status="failed", error="Invalid meta.json: ..."` cleanly without modifying files or aborting batch).
     - Reads `prompt.raw.md` (if present) else `prompt.md` as `baseline_prompt`.
     - Executes `adapter.execute(worktree_path=Path(tmp_dir), prompt=synth_prompt, model=config.model, timeout_seconds=config.timeout_seconds, extra_env=config.env, stream_progress=False, concurrent_mode=False)` inside a fresh empty `tempfile.TemporaryDirectory(prefix="swe_ai_bench_refine_")` per attempt.
     - Fail-closed: if `exec_res["timed_out"]` or `exec_res["tool_exit_code"] != 0`, fails attempt immediately without parsing partial stdout.
     - On PASS: writes `prompt.raw.md` atomically ONLY if absent (never overwriting an existing `prompt.raw.md`); atomically writes `prompt.md`; removes stale `prompt.rejected.md`; atomically updates `meta.json` (`prompt_quality="ready"`, `prompt_gaps=[]`, `prompt_source="synthesized"`, `prompt_synthesizer=f"{config.tool}:{config.model}"`).
     - On final FAILURE (after `1 + max_retries` attempts): keeps `prompt.md` untouched (and does not create/overwrite `prompt.raw.md`); atomically writes `prompt.rejected.md`; preserves `meta.json` completely unchanged if prior `prompt_quality == "ready"`, otherwise ensures `prompt_quality="needs_review"` without stamping `prompt_source="synthesized"`.
   - `cli.py` `refine-tasks` wiring & exit codes:
     - Flag-to-`RefineConfig` mapping: `--tasks-dir` (default `Path(".evals/tasks")`), `--tool` (default `"antigravity"`), `--model` (default `""`), `--command-template` (default `None`), `--argv` (`action="append", default=None` -> `tuple(args.argv) if args.argv is not None else None`), `--only-needs-review` (`action="store_true", default=False`), `--task-id` (`action="append", default=[]` -> `task_ids=tuple(args.task_id)`), `--timeout` (`type=int, default=180` -> `timeout_seconds=args.timeout`), `--max-retries` (`type=int, default=1` -> `max_retries=args.max_retries`), `--dry-run` (`action="store_true", default=False`), `--fail-on-error` (`action="store_true", default=False`).
     - `_format_refine_summary(summary: RefineSummary, dry_run: bool) -> str` (**Create** in `cli.py`): renders `[DRY RUN]` / counts header (`refined`, `skipped`, `failed`) plus table header `Task ID | Status | Attempts | Quality | Notes` with one row per `TaskRefineResult`.
     - Exit codes: `2` on validation/config error (`FileNotFoundError`/`ValueError` -> stderr `Error: ...`); `0` on `--dry-run`, `attempted_count == 0`, all succeeded, or partial success without `--fail-on-error`; `1` when `--fail-on-error` and `failed_count >= 1`, OR `attempted_count > 0 and refined_count == 0`.

---

## 2. File Change Map

*Target Scope & File Boundary (`Create | Modify | Delete`) & Zero-Decision Rule: Every path, module, test file, and doc touched by this initiative is settled below.*

| Path | Change Type | Purpose / Description |
| :--- | :--- | :--- |
| `tests/test_prompt_quality.py` | Create | Dedicated TDD test suite covering Layer 1 (enclosing merge/PR harvest excluding direct-to-main commits, Python/Go/TS/Rust/Java expanded contracts & doc-comments, balanced-paren parameter-checked non-Python suppression, `git show -> None` fallback, tightened CLI-flag regex, high-signal assertion literals vs. fixture/diagnostic exclusion) and Layer 3 (14-key `meta.json`, `prompt_quality`/`prompt_gaps`, `mine-tasks --require-ready`, `run` single `[Warning]` vs. `--strict-tasks` exit `2`, `BenchmarkOrchestrator(..., strict_tasks=True)`, auto-mining readiness, and legacy task compatibility) |
| `src/swe_ai_bench/models.py` | Modify | Add trailing defaulted `prompt_quality: str = "unknown"` and `prompt_gaps: list[str] = field(default_factory=list)` to `TaskSpec` |
| `src/swe_ai_bench/miner.py` | Modify | Add Layer 1 extractors (`_derive_tip_ref`, `_harvest_enclosing_merge_body`, `_extract_balanced_parens`, `_non_py_signature_fully_mentioned`, `_format_concise_doc`, expanded `_collect_py_public_symbols`, `_extract_expected_interfaces_with_docs`, `_extract_test_cli_flags`, `_extract_test_contract_literals`, `_build_prompt_text` doc & CLI-flag rendering) and Layer 3 readiness helpers (`REJECTION_REASON_KEYS += ("prompt_not_ready",)`, `MineConfig.require_ready`, `MinedCandidateSummary` readiness fields, `_assess_prompt_readiness`, `assess_suite_readiness`, `format_readiness_warning`, 14-key `_build_mined_meta`, `TaskLoader` metadata loading, `GitTaskMiner.mine_tasks_with_summary` readiness gating & `TaskSpec` population) |
| `src/swe_ai_bench/runner.py` | Modify | Add `strict_tasks: bool = False` to `BenchmarkOrchestrator.__init__()` calling `assess_suite_readiness(tasks)` and raising `ValueError(format_readiness_warning(...))` before any sandbox/adapter runs |
| `tests/test_miner_representative.py` | Modify | Update legacy 10-key `meta.json` exact-key-set assertion in `test_category_and_difficulty_grading_in_meta_json` (lines `772-789`) to the 14-key v1.5.0 schema; preserve all other tests unchanged |
| `tests/test_sandbox_and_miner.py` | Modify | Update legacy 10-key `expected_meta_keys` assertion in `test_git_task_miner_writes_meta_json_with_truncation_and_first_paragraph` (lines `284-311`) to the 14-key v1.5.0 schema; preserve all other assertions unchanged |
| `src/swe_ai_bench/refiner.py` | Create | New pure-stdlib Layer 2 prompt refinement engine (`REQUIRED_PROMPT_SECTIONS`, `RefineConfig`, `GateResult`, `TaskRefineResult`, `RefineSummary`, `validate_refine_config`, `filter_test_code_diff`, `extract_public_contracts_from_diff`, `extract_private_symbols_from_diff`, `extract_gt_body_shingles`, `build_refinement_prompt`, `extract_synthesized_markdown`, `verify_synthesized_prompt`, `TaskPromptRefiner`) |
| `tests/test_prompt_refiner.py` | Create | Dedicated TDD test suite covering Layer 2 (`validate_refine_config` including `--dry-run` adapter validation & traversal rejection, empty `TemporaryDirectory` isolation with `stream_progress=False, concurrent_mode=False`, zero-GT-body synthesis prompt, single-JSON/`conversation_id`-transcript/last-non-reasoning-JSONL/plain-text extraction, fail-closed timeout/non-zero exit, anti-leakage gate [test filenames, test functions, Go/polyglot private symbols, 6-token body shingles minus `test_diff` & `baseline_prompt`, home/git paths], 6-section structure & `test_code`-filtered coverage gate, bounded retry feedback loop, `prompt.raw.md` preservation across re-refinement, `prompt.rejected.md` & non-destructive `meta.json` on failed re-refinement of `ready` tasks, legacy/missing/corrupt bundle handling, `--only-needs-review`, `--dry-run`, and `cli.py refine-tasks` exit codes `0`/`1`/`2`) |
| `src/swe_ai_bench/cli.py` | Modify | Wire `--require-ready` and `Quality` summary column on `mine-tasks`; wire `--strict-tasks`, single `[Warning]` stderr output, and `ValueError` -> exit `2` on `run`; add `refine-tasks` subcommand, `_format_refine_summary()`, and deterministic exit codes `0`/`1`/`2` |
| `README.md` | Modify | Document Layer 1 enhanced mining (`--require-ready`, merge/PR body harvest, expanded contracts), Layer 2 `swe-ai-bench refine-tasks` workflow (`prompt.raw.md` auditability, empty tmpdir isolation, anti-leakage gate), and Layer 3 readiness warnings / `run --strict-tasks` |
| `docs/FEATURE-MAP.md` | Modify | Update `mine-tasks` and `run` entries and add `refine-tasks` under `## 3. Benchmark CLI` |
| `docs/INDEX.md` | Modify | Regenerated via `python3 .sdlc/scripts/generate_docs_index.py` |

*Delete*: None.

---

## 3. Micro-Stepped Execution Groups

### Execution Group 1: Layer 1 Offline Deterministic Contract Extraction (TDD)
- [x] **Step 1.1 (Red)**: Create `tests/test_prompt_quality.py` with failing unit & git-repo integration tests for: (a) `_harvest_enclosing_merge_body()` selecting earliest enclosing PR merge, stripping trailers/stats/boilerplate, and returning `""` for direct-to-main commits; (b) `_non_py_signature_fully_mentioned()` fixing Go bare-name suppression with balanced parens (`fn func(T) U`) and modifier exclusions; (c) Python AST extraction of public `ALL_CAPS` constants (no RHS values), `Enum`/`Flag` members, and `ast.AnnAssign` fields across both new and modified classes with single-sentence docstrings; (d) Go/TS/Rust/Java expanded constants, grouped Go `const`/`var`, struct/interface fields + tags, leading doc-comments (`<= 140` chars), and `_git_show_file() -> None` fallback; (e) `_extract_test_cli_flags()` tightened regex and `_extract_test_contract_literals()` assertion-only vs. diagnostic/fixture filtering. Verify targeted tests fail.
- [x] **Step 1.2 (Green)**: Implement all Layer 1 extraction helpers and `_build_prompt_text()` doc/CLI-flag rendering in `src/swe_ai_bench/miner.py` (preserving `_extract_expected_interfaces()` backward-compatible wrapper). Verify `tests/test_prompt_quality.py` Layer 1 tests and existing `tests/test_miner_representative.py` pass.
- [x] **Step 1.3 (Refactor & Verify)**: Clean up helper boundaries and run `make verify`.

### Execution Group 2: Layer 3 Readiness Tiering, 14-Key `meta.json` & Pre-Run Guard (TDD)
- [x] **Step 2.1 (Red)**: Append failing Layer 3 tests to `tests/test_prompt_quality.py` covering: `_assess_prompt_readiness()` (`ready` vs. `needs_review` and `prompt_gaps` cap 10), 14-key `meta.json` (`prompt_source` `"mined"` vs. `"mined_with_merge_pr"`), `mine-tasks --require-ready` (`rejection_counts["prompt_not_ready"]`), `TaskLoader.load_tasks()` legacy `"unknown"`/`[]` defaults, `GitTaskMiner.mine_tasks_with_summary()` populating `TaskSpec.prompt_quality`/`prompt_gaps`, `BenchmarkOrchestrator(..., strict_tasks=True)` raising `ValueError` with zero sandbox calls, and `cli.py run` single `[Warning]` on `stderr` vs. `--strict-tasks` exit `2` (including auto-mined tasks and legacy pass-through). Update the 2 intentional 10-key -> 14-key assertions in `tests/test_miner_representative.py:772-789` and `tests/test_sandbox_and_miner.py:284-311`. Verify targeted tests fail.
- [x] **Step 2.2 (Green)**: Implement additive `TaskSpec` fields in `src/swe_ai_bench/models.py`, readiness scoring/gating/metadata helpers in `src/swe_ai_bench/miner.py`, `strict_tasks: bool = False` guard in `src/swe_ai_bench/runner.py`, and `mine-tasks --require-ready`, `Quality` summary column, and `run --strict-tasks` / single `[Warning]` wiring in `src/swe_ai_bench/cli.py`. Verify all unit tests pass.
- [x] **Step 2.3 (Refactor & Verify)**: Run `make verify` and confirm zero regressions across all existing suites.

### Execution Group 3: Layer 2 Opt-In Isolated Prompt Refiner & Verification Gate (TDD)
- [x] **Step 3.1 (Red)**: Create `tests/test_prompt_refiner.py` with failing tests covering: `validate_refine_config()` bounds/mutually exclusive flags/`--dry-run` adapter validation/`--task-id` path-traversal rejection; `extract_public_contracts_from_diff()`, `extract_private_symbols_from_diff()` (aligned `camelCase`/`snake_case` `>= 5` chars for Go & polyglot, excluding `baseline_prompt`/`test_diff`), and `extract_gt_body_shingles()` (excluding `test_diff` and `baseline_prompt`); `extract_synthesized_markdown()` across single-JSON, `conversation_id` transcript resolution, last non-reasoning JSONL message (skipping `item.type="reasoning"`), `transcript_path` fallback, plain text, and outer Markdown fence unwrapping; `verify_synthesized_prompt()` anti-leakage/structure/coverage checks; `TaskPromptRefiner.refine_tasks()` empty `TemporaryDirectory` isolation (`stream_progress=False, concurrent_mode=False`), fail-closed on `timed_out`/`tool_exit_code != 0`, bounded retry feedback loop, `prompt.raw.md` preservation across re-refinement, `prompt.rejected.md` + preserving `meta.json` unchanged on failed re-refinement of `ready` tasks, `eval_patch.diff`/missing/corrupt `meta.json` handling, `--only-needs-review`, `--dry-run`, and `cli.py refine-tasks` exit codes `0`/`1`/`2`. Verify targeted tests fail.
- [x] **Step 3.2 (Green: Core Engine)**: Implement `src/swe_ai_bench/refiner.py` cleanly using pure Python 3.14+ stdlib and existing `create_adapter`, `_atomic_write_text`, `_is_safe_conversation_id`, `resolve_brain_dirs`, `_resolve_transcript_file`, and Layer 1 extractors.
- [x] **Step 3.3 (Green: CLI Wiring)**: Add `refine-tasks` subparser, `_format_refine_summary()`, and exit-code dispatch (`0`/`1`/`2`) to `src/swe_ai_bench/cli.py`. Verify all tests in `tests/test_prompt_refiner.py` pass.
- [x] **Step 3.4 (Refactor & Verify)**: Confirm zero leaked temp directories, zero forbidden tokens, and run `make verify`.

### Execution Group 4: Documentation & Full Gate Verification
- [x] **Step 4.1**: Update `README.md` with the 3-layer workflow (`mine-tasks --require-ready`, `refine-tasks` with `prompt.raw.md` diffing & isolation guarantees, and `run` warning / `--strict-tasks`).
- [x] **Step 4.2**: Update `docs/FEATURE-MAP.md` (`mine-tasks`, `run`, and new `refine-tasks` bullet under `## 3. Benchmark CLI`).
- [x] **Step 4.3**: Regenerate `docs/INDEX.md` (`python3 .sdlc/scripts/generate_docs_index.py`) and run full verification gates (`make verify`, `make eval`, `python3 .sdlc/scripts/check_docs_chain.py --require-plan-for-code --base main`, `python3 .sdlc/scripts/generate_docs_index.py --check`, `python3 .sdlc/scripts/check_agents_md.py`, `python3 .sdlc/scripts/agent_surfaces.py check`).

### Execution Group 5: Ship (Stage 5, `pr-review` only)
- [x] **Ship**: `pr-review` ticks this box and, in the same edit, sets `status: shipped` and `shipped: <sha>` (the implementation commit) on the feature branch before the merge. The engineer never ticks it.

### Execution Group 6: Amendment A1 (Live Calibration & Default Refiner Model)
*Pinned contracts (Spec §8):*
- `src/swe_ai_bench/miner.py`:
  - `_extract_test_contract_literals(test_code_diff: str, src_diff: str | None = None) -> list[str]`: when `src_diff` is a non-empty string, extract non-header added/context lines (`(ln.startswith("+") and not ln.startswith("+++")) or ln.startswith(" ")`, stripping the 1-char prefix) and retain each extracted literal only if present in that text (exact match when `_VERSION_LITERAL_RE.fullmatch(lit)` else case-insensitive substring); when `src_diff` is `None` or empty `""`, retain existing fallback behavior. Wire `src_diff` at `_evaluate_commit_static()`.
  - `_normalize_commit_headline(text: str) -> str` (**Create**): collapse whitespace, strip, lowercase, strip trailing `re.sub(r"\s*\(#\d+\)\s*$", "", ...)`, and strip trailing `.,:;!?`.
  - `_harvest_enclosing_merge_body(repo_path: Path, commit_sha: str, git_env: dict[str, str], tip_ref: str = "HEAD", commit_subject: str = "") -> str`: return `""` when `commit_subject` is non-empty and `_normalize_commit_headline(cleaned) == _normalize_commit_headline(commit_subject)`. Pass `commit_subject=subject` from `_evaluate_commit_static()`.
- `src/swe_ai_bench/refiner.py`:
  - Export `DEFAULT_REFINE_TOOL: str = "antigravity"` and `DEFAULT_REFINE_MODEL: str = "gemini-4-neon-high"`; update `RefineConfig.tool = DEFAULT_REFINE_TOOL` and `RefineConfig.model = DEFAULT_REFINE_MODEL`.
  - Pass `gt_diff or None` into `_extract_test_contract_literals(test_code_diff, gt_diff or None)` inside `TaskPromptRefiner.refine_tasks()`.
- `src/swe_ai_bench/cli.py`:
  - Import `DEFAULT_REFINE_TOOL`, `DEFAULT_REFINE_MODEL` from `swe_ai_bench.refiner`; set `refine-tasks` `--tool` default `DEFAULT_REFINE_TOOL` and `--model` default `DEFAULT_REFINE_MODEL` (explicit blank `--model ""` without `--dry-run` still exits `2`).
- Test updates:
  - `tests/test_prompt_quality.py`: update `TestRefineTasksCLI.test_refine_tasks_parser_defaults_and_all_flags` (`L1252`: `ns_def.model == "gemini-4-neon-high"`) and `test_refine_tasks_validation_errors_exit_2_without_adapter_calls` (`L1301`: test explicit blank `--model ""` and `"   "` instead of omitted `--model`); add Amendment A1 unit tests for `_extract_test_contract_literals(test_diff, src_diff)` (ground-truth-backed vs. `None`/empty fallback) and `_harvest_enclosing_merge_body(..., commit_subject=...)` duplicate-headline suppression.
  - `tests/test_prompt_refiner.py`: add assertions for `DEFAULT_REFINE_TOOL == "antigravity"`, `DEFAULT_REFINE_MODEL == "gemini-4-neon-high"`, `RefineConfig()` defaults, and `TaskPromptRefiner.refine_tasks()` filtering test-only fixture literals via `gt_diff` while falling back when `gt_diff == ""`.

- [x] **Step 6.1 (Red)**: Add failing Amendment A1 unit tests in `tests/test_prompt_quality.py` and `tests/test_prompt_refiner.py` and update `TestRefineTasksCLI` default-model assertions (`L1252`, `L1301`). Verify targeted tests fail.
- [x] **Step 6.2 (Green)**: Implement A1-1 (`src_diff` backing in `miner.py` & `refiner.py`), A1-2 (`commit_subject` duplicate merge-body suppression in `miner.py`), and A1-3 (`DEFAULT_REFINE_TOOL` / `DEFAULT_REFINE_MODEL` defaults in `refiner.py` & `cli.py`). Verify targeted tests pass.
- [x] **Step 6.3 (Refactor & Verify)**: Run `make verify` and `make eval`, confirming exit `0` with zero regressions.

---

## 4. Risk Matrix & Mitigations

| Risk | Severity | Mitigation Strategy |
| :--- | :--- | :--- |
| Enclosing merge lookup assigns a later PR merge to an earlier commit or a direct-to-main commit | High | Intersect `rev-list --ancestry-path --merges` with `--first-parent --merges`, pick earliest `common[-1]`, and require `merge-base --is-ancestor <sha> <M>^1` to exit non-zero; cover both PR-branch and direct-to-main commits in `tests/test_prompt_quality.py`. |
| Antigravity transcript fallback breaks inside empty `TemporaryDirectory` | High | Pass `stream_progress=False, concurrent_mode=False` to `BaseToolAdapter.execute()` AND resolve `conversation_id` from stdout JSON via `_is_safe_conversation_id()` + `resolve_brain_dirs()` + `_resolve_transcript_file()`; assert both in `tests/test_prompt_refiner.py`. |
| False-positive leakage rejection blocks valid prompts mentioning common domain words or commit phrases | Medium | Require `camelCase`/`snake_case` shape (`>= 5` chars) for Go and polyglot private symbols, exclude `baseline_prompt` & `test_diff` identifiers from private deny-list, and subtract both `test_diff` and `baseline_prompt` shingles in `extract_gt_body_shingles()`. |
| Failed re-refinement corrupts or downgrades an already-`ready` task | Medium | Fail closed on `timed_out`/`tool_exit_code != 0`, never overwrite existing `prompt.raw.md`, keep `prompt.md` untouched on final failure, write diagnostics to `prompt.rejected.md`, and leave `meta.json` unchanged if prior `prompt_quality == "ready"`. |
| Legacy 10-key `meta.json` suites or manual task folders break under `run --strict-tasks` | Medium | Default missing/unrecognized `prompt_quality` to `"unknown"` in `TaskLoader.load_tasks()` (never flagged as `needs_review`); handle missing/corrupt `meta.json` and `eval_patch.diff` gracefully in `refiner.py`. |
| Diff-scoped marker or legacy-token gates trip on new docs/code | Low | Keep zero workstation paths, zero private repo names, zero legacy agent tokens, zero em-dashes, and zero deferred task markers across all created and modified files. |

---

## 5. Proof of Correctness & Harness

- [x] **Command**: `make verify` exits code `0` (docs chain, index, directives, agent surfaces, boundaries, feature map, syntax, full unittest suite, diff-scoped marker gate).
- [x] **Command**: `make eval` exits code `0` (all AI regression evals passing).
- [x] **Command**: `python3 .sdlc/scripts/check_docs_chain.py --require-plan-for-code --base main` exits code `0`.
- [x] **Unit & Integration Tests**: All new tests in `tests/test_prompt_quality.py` and `tests/test_prompt_refiner.py` plus updated legacy tests pass with zero regressions.
- [x] **Zero Anti-Shortcuts**: Zero placeholder stubs, zero deferred-work markers, zero new third-party dependencies, and zero changes to `BenchmarkRunRecord` or `results.jsonl`.

---

## 6. Adversarial Review & Sign-Off

- **Plan Gate Verdict**: [x] PASSED by `adversarial-review` (stateless Goldfish review; Pass 1 -> Pass 2, 0 findings)
- **Sign-off**: [x] Approved by @cc4i on 2026-12-11 (mirrors front matter)
