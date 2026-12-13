"""Command-line interface for swe-ai-bench."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import re
import shlex
import sys

from swe_ai_bench import __version__
from swe_ai_bench.cloud import (
    DEFAULT_CLOUD_MACHINE_TYPE,
    DEFAULT_CLOUD_MAX_PARALLEL,
    DEFAULT_CLOUD_REGION,
    DEFAULT_SECRET_PREFIX,
    CloudRuntimeError,
    CloudValidationError,
    cloud_auth_check,
    cloud_auth_revoke,
    cloud_auth_set,
    cloud_leaderboard_run,
    cloud_merge,
    cloud_prebake,
    cloud_status,
    run_cloud_build,
)
from swe_ai_bench.cloud_schemas import (
    SchemaValidationError,
    validate_cloud_machine_type,
    validate_cloud_secret,
)
from swe_ai_bench.miner import (
    DEFAULT_SLICE_MODEL,
    DEFAULT_SLICE_TOOL,
    GitTaskMiner,
    MineConfig,
    MiningSummary,
    TaskLoader,
    assess_suite_readiness,
    format_readiness_warning,
    init_task_scaffold,
    parse_difficulty_mix,
)
from swe_ai_bench.models import MatrixEntry
from swe_ai_bench.refiner import (
    DEFAULT_REFINE_MODEL,
    DEFAULT_REFINE_TOOL,
    RefineConfig,
    RefineSummary,
    TaskPromptRefiner,
    validate_refine_options,
)
from swe_ai_bench.report import (
    generate_reports,
    load_records_from_jsonl,
    load_task_catalog,
    rescore_records,
)
from swe_ai_bench.runner import BenchmarkOrchestrator
from swe_ai_bench.slicer import CommitSlicer, SliceConfig, SliceSummary, validate_slice_config


DEFAULT_MATRIX = [
    MatrixEntry(tool="antigravity", model="opus-5.5-high"),
    MatrixEntry(tool="antigravity", model="gemini-4-neon-high"),
    MatrixEntry(tool="claude-code", model="claude-opus-5-5"),
]

_ALLOWED_MATRIX_KEYS = frozenset(
    {
        "id",
        "label",
        "canonical_model",
        "tool",
        "model",
        "command_template",
        "argv",
        "env",
        "timeout_seconds",
        "pricing",
        "image",
        "machine_type",
        "cloud_secret",
    }
)
_ALLOWED_PRICING_KEYS = frozenset(
    {"input", "output", "cache_read", "cache_write", "cache_write_1h"}
)
_MATRIX_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def _validate_pricing_object(raw_obj: object, context: str) -> dict[str, float]:
    if not isinstance(raw_obj, dict):
        raise ValueError(f"{context} must be a JSON object.")
    unknown_keys = set(raw_obj.keys()) - _ALLOWED_PRICING_KEYS
    if unknown_keys:
        raise ValueError(f"{context} contains unsupported keys: {sorted(unknown_keys)}")
    if "input" not in raw_obj or "output" not in raw_obj:
        raise ValueError(f"{context} requires both 'input' and 'output' USD/1M token rates.")
    validated: dict[str, float] = {}
    for key, value in raw_obj.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{context} key '{key}' must be a finite non-negative number.")
        fval = float(value)
        if not math.isfinite(fval) or fval < 0.0:
            raise ValueError(f"{context} key '{key}' must be a finite non-negative number.")
        validated[key] = fval
    return validated


def _load_pricing_file(pricing_path: Path | None) -> dict[str, dict[str, float]] | None:
    if pricing_path is None:
        return None
    if not pricing_path.is_file():
        raise FileNotFoundError(f"Pricing config file not found: {pricing_path}")
    try:
        raw = json.loads(pricing_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in pricing config {pricing_path}: {exc}") from exc
    if not isinstance(raw, dict) or len(raw) == 0:
        raise ValueError(f"Pricing config {pricing_path} must be a non-empty JSON object.")
    catalog: dict[str, dict[str, float]] = {}
    for model_key, rate_obj in raw.items():
        if not isinstance(model_key, str) or not model_key.strip() or len(model_key.strip()) > 128:
            raise ValueError(
                f"Pricing config {pricing_path} has invalid model key {model_key!r} (must be 1..128 chars)."
            )
        norm_key = model_key.strip()
        if norm_key in catalog:
            raise ValueError(f"Pricing config {pricing_path} contains duplicate model key '{norm_key}'.")
        catalog[norm_key] = _validate_pricing_object(
            rate_obj,
            f"Pricing entry '{norm_key}' in {pricing_path}",
        )
    return catalog


def _load_matrix_file(matrix_path: Path | None) -> list[MatrixEntry]:
    if matrix_path is None:
        return list(DEFAULT_MATRIX)
    if not matrix_path.is_file():
        raise FileNotFoundError(f"Matrix config file not found: {matrix_path}")
    try:
        raw = json.loads(matrix_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in matrix config {matrix_path}: {exc}") from exc
    if not isinstance(raw, list) or len(raw) == 0:
        raise ValueError(f"Matrix config {matrix_path} must be a non-empty JSON array.")
    entries: list[MatrixEntry] = []
    seen_config_ids: set[str] = set()
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"Matrix entry #{idx} in {matrix_path} must be a JSON object.")
        unknown_keys = set(item.keys()) - _ALLOWED_MATRIX_KEYS
        if unknown_keys:
            raise ValueError(
                f"Matrix entry #{idx} in {matrix_path} contains unsupported keys: {sorted(unknown_keys)}"
            )
        tool = item.get("tool")
        model = item.get("model")
        if not isinstance(tool, str) or not tool.strip() or len(tool.strip()) > 64:
            raise ValueError(
                f"Matrix entry #{idx} in {matrix_path} requires a non-empty string 'tool' (1..64 chars)."
            )
        if not isinstance(model, str) or not model.strip() or len(model.strip()) > 128:
            raise ValueError(
                f"Matrix entry #{idx} in {matrix_path} requires a non-empty string 'model' (1..128 chars)."
            )

        entry_id = item.get("id")
        if entry_id is not None:
            if (
                not isinstance(entry_id, str)
                or not _MATRIX_ID_RE.fullmatch(entry_id)
                or entry_id in (".", "..")
                or ".." in entry_id
            ):
                raise ValueError(
                    f"Matrix entry #{idx} in {matrix_path} has invalid 'id' "
                    "(must match ^[A-Za-z0-9._:-]{1,128}$ and must not contain '..')."
                )

        label = item.get("label")
        if label is not None:
            if not isinstance(label, str) or not label.strip() or len(label.strip()) > 160:
                raise ValueError(
                    f"Matrix entry #{idx} in {matrix_path} has invalid 'label' (must be 1..160 chars)."
                )
            label = label.strip()

        canonical_model = item.get("canonical_model")
        if canonical_model is not None:
            if (
                not isinstance(canonical_model, str)
                or not canonical_model.strip()
                or len(canonical_model.strip()) > 128
            ):
                raise ValueError(
                    f"Matrix entry #{idx} in {matrix_path} has invalid 'canonical_model' "
                    "(must be 1..128 chars)."
                )
            canonical_model = canonical_model.strip()

        cmd_tmpl = item.get("command_template")
        if cmd_tmpl is not None:
            if not isinstance(cmd_tmpl, str) or not cmd_tmpl.strip():
                raise ValueError(
                    f"Matrix entry #{idx} in {matrix_path} has invalid 'command_template' "
                    "(must be null or non-empty string)."
                )
            cmd_tmpl = cmd_tmpl.strip()
            try:
                cmd_tokens = shlex.split(cmd_tmpl)
            except ValueError as exc:
                raise ValueError(
                    f"Matrix entry #{idx} in {matrix_path} has invalid 'command_template' syntax: {exc}"
                ) from exc
            if not cmd_tokens or not cmd_tokens[0].strip():
                raise ValueError(
                    f"Matrix entry #{idx} in {matrix_path} has empty executable in 'command_template'."
                )

        argv_tuple: tuple[str, ...] | None = None
        if "argv" in item and item["argv"] is not None:
            raw_argv = item["argv"]
            if (
                not isinstance(raw_argv, list)
                or len(raw_argv) == 0
                or any(not isinstance(tok, str) for tok in raw_argv)
                or not raw_argv[0].strip()
            ):
                raise ValueError(
                    f"Matrix entry #{idx} in {matrix_path} has invalid 'argv' "
                    "(must be a non-empty array of strings with non-empty executable)."
                )
            argv_tuple = tuple(raw_argv)

        if cmd_tmpl is not None and argv_tuple is not None:
            raise ValueError(
                f"Matrix entry #{idx} in {matrix_path} cannot set both 'command_template' and 'argv'."
            )

        timeout_seconds: int | None = None
        if "timeout_seconds" in item and item["timeout_seconds"] is not None:
            raw_timeout = item["timeout_seconds"]
            if (
                isinstance(raw_timeout, bool)
                or not isinstance(raw_timeout, int)
                or raw_timeout < 1
                or raw_timeout > 86400
            ):
                raise ValueError(
                    f"Matrix entry #{idx} in {matrix_path} has invalid 'timeout_seconds' "
                    "(must be an integer between 1 and 86400)."
                )
            timeout_seconds = raw_timeout

        pricing_override: dict[str, float] | None = None
        if "pricing" in item and item["pricing"] is not None:
            pricing_override = _validate_pricing_object(
                item["pricing"],
                f"Matrix entry #{idx} 'pricing' in {matrix_path}",
            )

        if "env" in item:
            raw_env = item["env"]
            if not isinstance(raw_env, dict) or any(
                not isinstance(k, str) or not isinstance(v, str) for k, v in raw_env.items()
            ):
                raise ValueError(
                    f"Matrix entry #{idx} in {matrix_path} has invalid 'env' (must be a string->string object)."
                )
            env_map = dict(raw_env)
        else:
            env_map = {}

        image_val: str | None = None
        if "image" in item and item["image"] is not None:
            raw_img = item["image"]
            if (
                not isinstance(raw_img, str)
                or not raw_img.strip()
                or len(raw_img.strip()) > 256
                or any(ch.isspace() for ch in raw_img.strip())
                or "\x00" in raw_img
            ):
                raise ValueError(
                    f"Matrix entry #{idx} in {matrix_path} has invalid 'image' (must be 1..256 non-whitespace chars)."
                )
            image_val = raw_img.strip()

        machine_type_val: str | None = None
        if "machine_type" in item and item["machine_type"] is not None:
            raw_mt = item["machine_type"]
            if not isinstance(raw_mt, str):
                raise ValueError(
                    f"Matrix entry #{idx} in {matrix_path} has invalid 'machine_type' (must be a string)."
                )
            machine_type_val = validate_cloud_machine_type(raw_mt)

        cloud_secret_val: str | None = None
        if "cloud_secret" in item and item["cloud_secret"] is not None:
            raw_sec = item["cloud_secret"]
            if not isinstance(raw_sec, str):
                raise ValueError(
                    f"Matrix entry #{idx} in {matrix_path} has invalid 'cloud_secret' (must be a string)."
                )
            cloud_secret_val = validate_cloud_secret(raw_sec)

        entry = MatrixEntry(
            tool=tool.strip(),
            model=model.strip(),
            command_template=cmd_tmpl,
            env=env_map,
            id=entry_id,
            label=label,
            canonical_model=canonical_model,
            argv=argv_tuple,
            timeout_seconds=timeout_seconds,
            pricing=pricing_override,
            image=image_val,
            machine_type=machine_type_val,
            cloud_secret=cloud_secret_val,
        )
        if entry.config_id in seen_config_ids:
            raise ValueError(
                f"Matrix config {matrix_path} contains duplicate config_id '{entry.config_id}'. "
                "Specify unique 'id' values for distinct A/B entries."
            )
        seen_config_ids.add(entry.config_id)
        entries.append(entry)
    return entries


def _coerce_timeout_cli_value(raw: str) -> int | str:
    s = raw.strip()
    if s == "auto":
        return "auto"
    if re.fullmatch(r"[+-]?[0-9]+", s):
        return int(s)
    return s


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="swe-ai-bench",
        description="Universal Automated SWE AI Benchmark Harness (Model-vs-Model & Cross-Tool)",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"swe-ai-bench v{__version__}",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    # 1. init-task
    p_init = sub.add_parser("init-task", help="Scaffold a new benchmark task folder")
    p_init.add_argument("--tasks-dir", type=Path, default=Path(".evals/tasks"), help="Tasks directory")
    p_init.add_argument("--id", required=True, help="Task ID (e.g. TASK-001)")
    p_init.add_argument("--base-commit", default="HEAD", help="Git commit SHA before fix")

    # 2. mine-tasks
    p_mine = sub.add_parser(
        "mine-tasks",
        help="Automatically mine benchmark tasks from a target repository's Git commit history",
    )
    p_mine.add_argument("--repo", type=Path, required=True, help="Target Git repository path")
    p_mine.add_argument("--output", type=Path, default=Path(".evals/tasks"), help="Output tasks directory")
    p_mine.add_argument("--max-tasks", type=int, default=10, help="Maximum number of tasks to mine")
    p_mine.add_argument("--max-commits", type=int, default=500, help="Maximum commits to scan per history pass")
    p_mine.add_argument("--rev-range", default=None, help="Optional single Git ref/range (e.g. v1.0..HEAD)")
    p_mine.add_argument("--since", default=None, help="Optional lower commit date bound (--since=<date>)")
    p_mine.add_argument("--until", default=None, help="Optional upper commit date bound (--until=<date>)")
    p_mine.add_argument(
        "--history-mode",
        choices=("auto", "commits", "merges"),
        default="auto",
        help="Commit scan mode: auto (commits + PR merge fallback), commits, or merges",
    )
    p_mine.add_argument(
        "--strategy",
        choices=("balanced", "recent"),
        default="balanced",
        help="Task selection strategy: balanced (stratified diversity) or recent (chronological)",
    )
    p_mine.add_argument("--min-lines", type=int, default=5, help="Minimum changed production source lines")
    p_mine.add_argument(
        "--max-lines",
        type=int,
        default=250,
        help="Maximum effective (language-normalized) changed production source lines",
    )
    p_mine.add_argument("--max-files", type=int, default=6, help="Maximum changed production source files")
    p_mine.add_argument("--max-hunks", type=int, default=24, help="Maximum diff hunks across production source files")
    p_mine.add_argument("--min-test-lines", type=int, default=1, help="Minimum added non-comment test code lines")
    p_mine.add_argument("--max-test-lines", type=int, default=1000, help="Maximum added non-comment test code lines")
    p_mine.add_argument(
        "--difficulty-mix",
        default="30,50,20",
        help="Comma-separated Easy,Medium,Hard percentage mix summing to 100 (enforced when --max-tasks > 3 and strategy=balanced)",
    )
    p_mine.add_argument(
        "--slice-on-shortfall",
        dest="slice_on_shortfall",
        action="store_true",
        default=True,
        help="Invoke isolated LLM commit slicing automatically when Easy/Medium quotas fall short (default)",
    )
    p_mine.add_argument(
        "--no-slice",
        dest="slice_on_shortfall",
        action="store_false",
        help="Disable LLM commit slicing on quota shortfalls (deterministic, zero LLM cost)",
    )
    p_mine.add_argument("--slice-tool", default=DEFAULT_SLICE_TOOL, help=f"Slicer agent tool (default: {DEFAULT_SLICE_TOOL})")
    p_mine.add_argument("--slice-model", default=DEFAULT_SLICE_MODEL, help=f"Slicer agent model (default: {DEFAULT_SLICE_MODEL})")
    p_mine.add_argument("--slice-command-template", default=None, help="Optional command template for custom/template slicer")
    p_mine.add_argument("--slice-timeout", type=int, default=180, help="Per-attempt slicer timeout in seconds (1..86400)")
    p_mine.add_argument("--slice-max-attempts", type=int, default=2, help="Max slicer attempts per parent commit (1..5)")
    p_mine.add_argument("--slice-max-parents", type=int, default=3, help="Max oversized parent commits to attempt slicing per run")
    p_mine.add_argument(
        "--prompt-hints",
        choices=("dir", "none", "files"),
        default="dir",
        help="Prompt scope hint level: dir (subsystem dirs), none, or files (exact paths)",
    )
    p_mine.add_argument(
        "--include-path",
        action="append",
        default=[],
        help="Repeatable repo-root-anchored glob/prefix to include (e.g. backend/**)",
    )
    p_mine.add_argument(
        "--exclude-path",
        action="append",
        default=[],
        help="Repeatable repo-root-anchored glob/prefix to exclude",
    )
    p_mine.add_argument(
        "--lang",
        action="append",
        default=[],
        help="Repeatable source language filter (e.g. python, typescript, go)",
    )
    p_mine.add_argument(
        "--allow-mixed-stacks",
        action="store_true",
        default=False,
        help="Allow commits mixing multiple runtime language stacks",
    )
    p_mine.add_argument(
        "--allow-manifest-changes",
        action="store_true",
        default=False,
        help="Allow commits touching dependency manifests (still excluded from ground_truth.diff)",
    )
    p_mine.add_argument(
        "--include-noise",
        action="store_true",
        default=False,
        help="Include commits with noise prefixes (chore:, docs:, Revert, WIP, etc.)",
    )
    p_mine.add_argument(
        "--auto-test-cmd",
        action="store_true",
        default=False,
        help="Auto-detect and write per-task test_cmd.txt for supported stacks",
    )
    p_mine.add_argument(
        "--verify",
        action="store_true",
        default=False,
        help="Validate FAIL_TO_PASS and oracle pass inside an ephemeral WorktreeSandbox",
    )
    p_mine.add_argument(
        "--verify-cmd",
        default=None,
        help="Explicit verification command (implies --verify; tokenized with shlex.split)",
    )
    p_mine.add_argument(
        "--verify-timeout",
        type=int,
        default=120,
        help="Per-check timeout in seconds during --verify",
    )
    p_mine.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Preview selected candidates and rejection counts without writing to disk",
    )
    p_mine.add_argument(
        "--overwrite",
        action="store_true",
        default=False,
        help="Overwrite previously mined SHA folders starting from TASK-001 (preserves manual folders)",
    )
    p_mine.add_argument(
        "--require-ready",
        action="store_true",
        default=False,
        help="Exclude commits whose mined prompt is classified as needs_review",
    )
    p_mine.add_argument(
        "--refine",
        dest="refine_prompts",
        action="store_true",
        default=True,
        help="Automatically refine mined non-sliced task prompts via refine-tasks across all languages (default)",
    )
    p_mine.add_argument(
        "--no-refine",
        dest="refine_prompts",
        action="store_false",
        help="Skip mandatory post-mine prompt refinement (not recommended for production benchmarks)",
    )
    p_mine.add_argument(
        "--refine-tool",
        default=DEFAULT_REFINE_TOOL,
        help=f"Refiner adapter tool name (default: {DEFAULT_REFINE_TOOL})",
    )
    p_mine.add_argument(
        "--refine-model",
        default=DEFAULT_REFINE_MODEL,
        help=f"Refiner model name (default: {DEFAULT_REFINE_MODEL})",
    )
    p_mine.add_argument(
        "--refine-command-template",
        default=None,
        help="Optional command template for custom/template refiner adapter",
    )
    p_mine.add_argument(
        "--refine-timeout",
        type=int,
        default=180,
        help="Per-attempt refiner timeout in seconds (1..86400)",
    )
    p_mine.add_argument(
        "--refine-max-retries",
        type=int,
        default=1,
        help="Maximum refiner verification-feedback retries after attempt 1 (0..3)",
    )

    # 3. run
    p_run = sub.add_parser(
        "run",
        help="Run the automated (Tool x Model x Task) benchmark matrix on a target repo",
    )
    p_run.add_argument("--repo", type=Path, required=True, help="Target Git repository path")
    p_run.add_argument("--tasks-dir", type=Path, default=Path(".evals/tasks"), help="Tasks directory")
    p_run.add_argument("--output-dir", type=Path, default=Path(".evals/results"), help="Output directory")
    p_run.add_argument("--matrix", type=Path, default=None, help="Optional JSON matrix config file")
    p_run.add_argument(
        "--test-cmd",
        default="python3 -m unittest discover tests -v",
        help="Verification test command to run in worktree",
    )
    p_run.add_argument("--lint-cmd", default=None, help="Optional linter command")
    p_run.add_argument(
        "--timeout",
        type=_coerce_timeout_cli_value,
        default=600,
        help="Per-run timeout in seconds (1..86400) or 'auto' for per-task difficulty budgets (300/600/900)",
    )
    p_run.add_argument(
        "--repeats",
        type=int,
        default=1,
        help="Number of independent trials per (task, config) (1..100)",
    )
    p_run.add_argument(
        "--concurrency",
        type=int,
        default=1,
        help="Maximum parallel worker threads executing independent runs (1..64)",
    )
    p_run.add_argument(
        "--pricing",
        type=Path,
        default=None,
        help="Optional JSON pricing catalog file (USD per 1M tokens)",
    )
    p_run.add_argument(
        "--sandbox-isolation",
        choices=("hooks", "full", "none"),
        default="hooks",
        help="Neutralize target-repo agent controls during execution (restored before verify): hooks (default), full, or none",
    )
    p_run.add_argument(
        "--strict-tasks",
        action="store_true",
        default=False,
        help="Fail fast (exit 2) before execution if any task has prompt_quality == 'needs_review'",
    )
    p_run.add_argument(
        "--isolate-global-config",
        action="store_true",
        default=False,
        help="Isolate workstation-global skills, rules, plugins, hooks, and MCP configs while retaining allowlisted auth",
    )
    p_run.add_argument(
        "--backend",
        choices=("local", "cloud-build"),
        default="local",
        help="Execution backend: local (default) or cloud-build",
    )
    p_run.add_argument("--cloud-project", default=None, help="GCP project ID for Cloud Build backend")
    p_run.add_argument(
        "--cloud-region",
        default=DEFAULT_CLOUD_REGION,
        help=f"GCP region for Cloud Build / Artifact Registry (default: {DEFAULT_CLOUD_REGION})",
    )
    p_run.add_argument("--cloud-bucket", default=None, help="GCS bucket for Cloud Build sweep staging")
    p_run.add_argument("--cloud-registry", default=None, help="Optional Artifact Registry base URI")
    p_run.add_argument("--cloud-service-account", default=None, help="Optional Cloud Build service account email")
    p_run.add_argument(
        "--cloud-machine-type",
        default=DEFAULT_CLOUD_MACHINE_TYPE,
        help=f"Cloud Build VM machine type (default: {DEFAULT_CLOUD_MACHINE_TYPE})",
    )
    p_run.add_argument(
        "--cloud-max-parallel",
        type=int,
        default=DEFAULT_CLOUD_MAX_PARALLEL,
        help=f"Maximum parallel Cloud Build worker shards (1..50, default: {DEFAULT_CLOUD_MAX_PARALLEL})",
    )
    p_run.add_argument(
        "--cloud-secret-prefix",
        default=DEFAULT_SECRET_PREFIX,
        help=f"Secret Manager prefix for per-harness secrets (default: {DEFAULT_SECRET_PREFIX})",
    )
    p_run.add_argument("--cloud-base-image", default=None, help="Optional full Artifact Registry image URI override")
    p_run.add_argument("--cloud-image-tag", default=None, help="Optional Artifact Registry tag across canonical harnesses")
    p_run.add_argument(
        "--cloud-finalize-dispatch",
        default=None,
        help="Optional GitHub OWNER/REPO to queue an E2_MEDIUM Finalizer dispatching leaderboard-ready",
    )
    p_run.add_argument(
        "--cloud-hybrid-local",
        action="append",
        default=[],
        help="Repeatable harness/tool name to execute locally via IsolatedGlobalAgentEnv alongside Cloud Build shards",
    )
    p_run.add_argument(
        "--cloud-artifacts",
        choices=("full", "minimal"),
        default="full",
        help="Cloud Build GCS artifact upload mode: full (default) or minimal",
    )
    p_run.add_argument(
        "--cloud-dry-run",
        action="store_true",
        default=False,
        help="Validate inputs, resolve image digests, build truncated bundle locally, and print plan without uploading/submitting",
    )
    wait_grp = p_run.add_mutually_exclusive_group()
    wait_grp.add_argument(
        "--cloud-wait",
        dest="cloud_wait",
        action="store_true",
        default=False,
        help="Poll Cloud Build status and auto-run cloud merge when all shards complete",
    )
    wait_grp.add_argument(
        "--cloud-no-wait",
        dest="cloud_wait",
        action="store_false",
        help="Submit Cloud Build shards asynchronously and exit immediately (default)",
    )
    p_run.add_argument("--sweep-id", default=None, help="Optional explicit sweep ID (^[a-z0-9_-]{8,64}$)")

    # 4. report
    p_rep = sub.add_parser("report", help="Regenerate Markdown & HTML reports from results.jsonl")
    p_rep.add_argument("--input", type=Path, required=True, help="Path to results.jsonl")
    p_rep.add_argument("--output-dir", type=Path, required=True, help="Output directory for reports")
    p_rep.add_argument("--tasks-dir", type=Path, default=None, help="Optional tasks directory for meta.json lookup")
    p_rep.add_argument(
        "--rescore",
        action="store_true",
        default=False,
        help="Non-destructively re-parse archive logs and/or re-price results.jsonl into a distinct --output-dir",
    )
    p_rep.add_argument(
        "--pricing",
        type=Path,
        default=None,
        help="Optional JSON pricing catalog file (USD per 1M tokens; requires --rescore or --estimate-unmeasured-cache-writes)",
    )
    p_rep.add_argument(
        "--estimate-unmeasured-cache-writes",
        action="store_true",
        default=False,
        help="Opt-in sensitivity pricing transferring lower-bound cache writes from uncached input (implies --rescore)",
    )
    p_rep.add_argument(
        "--cache-write-ttl",
        choices=("5m", "1h"),
        default="5m",
        help="Cache-write TTL rate for sensitivity estimation: 5m (default) or 1h",
    )

    # 5. monitor
    p_mon = sub.add_parser(
        "monitor",
        help="Inspect or live-stream status/logs of background benchmark conversations",
    )
    p_mon.add_argument(
        "--brain-dir",
        type=Path,
        default=None,
        help="Path to Antigravity brain directory (defaults to $ANTIGRAVITY_BRAIN_DIR, or auto-scans Antigravity CLI and IDE brain directories)",
    )
    p_mon.add_argument("--limit", type=int, default=5, help="Number of recent conversations to summarize")
    p_mon.add_argument(
        "--follow",
        dest="follow",
        action="store_true",
        default=True,
        help="Follow live transcript steps of the most recent conversation (default)",
    )
    p_mon.add_argument(
        "--no-follow",
        dest="follow",
        action="store_false",
        help="Print current conversation status snapshot and exit immediately",
    )
    p_mon.add_argument(
        "--full",
        action="store_true",
        default=False,
        help="Print full untruncated thinking and output blocks",
    )

    # 6. refine-tasks
    p_ref = sub.add_parser(
        "refine-tasks",
        help="Synthesize issue-style prompts for mined tasks inside an isolated empty directory",
    )
    p_ref.add_argument("--tasks-dir", type=Path, default=Path(".evals/tasks"), help="Tasks directory")
    p_ref.add_argument(
        "--tool",
        default=DEFAULT_REFINE_TOOL,
        help=f"Coding agent adapter tool name (default: {DEFAULT_REFINE_TOOL})",
    )
    p_ref.add_argument(
        "--model",
        default=DEFAULT_REFINE_MODEL,
        help=f"Model name for prompt synthesis (default: {DEFAULT_REFINE_MODEL}; explicit empty string fails unless --dry-run)",
    )
    p_ref.add_argument(
        "--command-template",
        default=None,
        help="Optional command template string for custom/template adapters (mutually exclusive with --argv)",
    )
    p_ref.add_argument(
        "--argv",
        action="append",
        default=None,
        help="Repeatable argv token for custom/template adapters (mutually exclusive with --command-template)",
    )
    p_ref.add_argument(
        "--only-needs-review",
        action="store_true",
        default=False,
        help="Only refine tasks whose meta.json prompt_quality is 'needs_review'",
    )
    p_ref.add_argument(
        "--task-id",
        action="append",
        default=[],
        help="Repeatable task folder ID to target (defaults to all task directories)",
    )
    p_ref.add_argument(
        "--timeout",
        type=int,
        default=180,
        help="Per-attempt synthesizer timeout in seconds (1..86400)",
    )
    p_ref.add_argument(
        "--max-retries",
        type=int,
        default=1,
        help="Maximum verification-feedback retries after attempt 1 (0..3)",
    )
    p_ref.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Validate configuration and preview target tasks without calling any adapter or modifying files",
    )
    p_ref.add_argument(
        "--fail-on-error",
        action="store_true",
        default=False,
        help="Exit 1 if any attempted task fails (even when other tasks succeed)",
    )

    # 7. slice-tasks
    p_slice = sub.add_parser(
        "slice-tasks",
        help="Decompose a multi-concern commit into verified Easy/Medium benchmark slices using an isolated CLI agent",
    )
    p_slice.add_argument("--repo", type=Path, required=True, help="Target Git repository path")
    p_slice.add_argument("--commit", required=True, help="Target commit SHA/ref to decompose")
    p_slice.add_argument("--output", type=Path, default=Path(".evals/tasks"), help="Output tasks directory")
    p_slice.add_argument(
        "--target-difficulty",
        choices=("auto", "Easy", "Medium"),
        default="auto",
        help="Allowed slice difficulty tiers: auto (Easy or Medium), Easy, or Medium",
    )
    p_slice.add_argument("--max-slices", type=int, default=3, help="Maximum slices to extract per commit (1..10)")
    p_slice.add_argument("--tool", default=DEFAULT_SLICE_TOOL, help=f"Slicer coding agent tool (default: {DEFAULT_SLICE_TOOL})")
    p_slice.add_argument("--model", default=DEFAULT_SLICE_MODEL, help=f"Slicer model name (default: {DEFAULT_SLICE_MODEL})")
    p_slice.add_argument("--command-template", default=None, help="Optional command template for custom/template slicer")
    p_slice.add_argument("--timeout", type=int, default=180, help="Per-attempt slicer timeout in seconds (1..86400)")
    p_slice.add_argument("--max-attempts", type=int, default=2, help="Max verification-feedback attempts (1..5)")
    p_slice.add_argument("--verify-cmd", default=None, help="Explicit verification command (tokenized with shlex.split)")
    p_slice.add_argument("--verify-timeout", type=int, default=120, help="Per-check verification timeout in seconds (1..3600)")
    p_slice.add_argument("--dry-run", action="store_true", default=False, help="Validate commit and config without calling slicer or writing files")
    p_slice.add_argument("--overwrite", action="store_true", default=False, help="Overwrite previously sliced folders for this parent commit")

    # 8. cloud
    p_cloud = sub.add_parser("cloud", help="Manage Cloud Build credentials, prebaked images, sweeps, and merges")
    cloud_sub = p_cloud.add_subparsers(dest="cloud_command", required=True)

    # 8a. cloud auth
    p_auth = cloud_sub.add_parser("auth", help="Manage per-harness Secret Manager credentials")
    auth_sub = p_auth.add_subparsers(dest="auth_command", required=True)

    p_auth_set = auth_sub.add_parser("set", help="Store a CredentialEnvelope in Secret Manager")
    p_auth_set.add_argument("harness", help="Target harness (claude, codex, agy, or custom)")
    p_auth_set.add_argument("--mode", required=True, help="Credential mode: api-key, oauth-token, auth-bundle, vertex-adc, litellm")
    p_auth_set.add_argument("--from-env", action="append", default=[], help="Environment variable name to read secret from")
    p_auth_set.add_argument("--from-file", type=Path, action="append", default=[], help="Regular non-symlink credential file path")
    p_auth_set.add_argument("--from-home", action="store_true", default=False, help="Collect allowlisted auth files from $HOME")
    p_auth_set.add_argument("--stdin", action="store_true", default=False, help="Read credential payload from stdin")
    p_auth_set.add_argument("--vertex-region", default="global", help="Vertex AI region for vertex-adc mode (default: global)")
    p_auth_set.add_argument("--cloud-project", required=True, help="GCP project ID")
    p_auth_set.add_argument("--cloud-service-account", default=None, help="Optional Cloud Build service account email")
    p_auth_set.add_argument("--secret-name", default=None, help="Optional Secret Manager secret name override")

    p_auth_chk = auth_sub.add_parser("check", help="Verify Secret Manager secrets and Cloud Build SA IAM bindings")
    p_auth_chk.add_argument("--harness", default="all", help="Harness to check (claude, codex, agy, or all)")
    p_auth_chk.add_argument("--cloud-project", required=True, help="GCP project ID")
    p_auth_chk.add_argument("--cloud-service-account", default=None, help="Optional Cloud Build service account email")
    p_auth_chk.add_argument("--secret-prefix", default=DEFAULT_SECRET_PREFIX, help="Secret Manager name prefix")
    p_auth_chk.add_argument("--secret-name", default=None, help="Optional Secret Manager secret name override")

    p_auth_rev = auth_sub.add_parser("revoke", help="Destroy Secret Manager credential versions for a harness")
    p_auth_rev.add_argument("harness", help="Target harness (claude, codex, agy, or custom)")
    p_auth_rev.add_argument("--cloud-project", required=True, help="GCP project ID")
    p_auth_rev.add_argument("--secret-name", default=None, help="Optional Secret Manager secret name override")

    # 8b. cloud prebake
    p_prebake = cloud_sub.add_parser("prebake", help="Build and smoke-verify harness images on Google Cloud Build")
    p_prebake.add_argument("--cloud-project", required=True, help="GCP project ID")
    p_prebake.add_argument("--cloud-region", default=DEFAULT_CLOUD_REGION, help="GCP region")
    p_prebake.add_argument(
        "--cloud-bucket",
        default=None,
        help="Optional GCS bucket for Cloud Build source staging under prebake-staging/",
    )
    p_prebake.add_argument("--cloud-registry", default=None, help="Artifact Registry base URI")
    p_prebake.add_argument("--harness", default="all", help="Harness to prebake (claude, codex, agy, or all)")
    p_prebake.add_argument("--target-dockerfile", type=Path, default=None, help="Optional overlay Dockerfile layering FROM ${BASE_IMAGE}")
    p_prebake.add_argument("--image-tag", default=None, help="Optional custom image tag (e.g. java21)")
    promo_grp = p_prebake.add_mutually_exclusive_group()
    promo_grp.add_argument("--promote-latest", dest="promote_latest", action="store_true", default=None, help="Promote built image to :latest after smoke passes")
    promo_grp.add_argument("--no-promote-latest", dest="promote_latest", action="store_false", help="Do not advance :latest tag")

    # 8c. cloud status
    p_cstatus = cloud_sub.add_parser("status", help="Inspect ShardStatus progress and optional Cloud Build logs")
    p_cstatus.add_argument("--sweep-id", required=True, help="Sweep ID")
    p_cstatus.add_argument("--cloud-bucket", required=True, help="GCS bucket")
    p_cstatus.add_argument("--shard", default=None, help="Optional shard ID to stream logs for (requires --cloud-project)")
    p_cstatus.add_argument("--cloud-project", default=None, help="GCP project ID (required when --shard is passed)")
    p_cstatus.add_argument("--cloud-region", default=DEFAULT_CLOUD_REGION, help="GCP region")
    p_cstatus.add_argument("--follow", action="store_true", default=False, help="Poll until shards reach terminal state or stream shard log")
    p_cstatus.add_argument("--poll-seconds", type=int, default=10, help="Polling interval seconds (default: 10)")

    # 8d. cloud merge
    p_cmerge = cloud_sub.add_parser("merge", help="Download deduplicated shard results and generate reports")
    p_cmerge.add_argument("--sweep-id", required=True, help="Sweep ID")
    p_cmerge.add_argument("--cloud-bucket", required=True, help="GCS bucket")
    p_cmerge.add_argument("--output-dir", type=Path, required=True, help="Local output directory for results and reports")
    p_cmerge.add_argument("--tasks-dir", type=Path, default=None, help="Optional tasks directory for meta.json enrichment")
    p_cmerge.add_argument("--include-artifacts", action="store_true", default=False, help="Download forensic run artifacts into <output-dir>/runs/")

    # 8e. cloud leaderboard-run
    p_lb = cloud_sub.add_parser("leaderboard-run", help="Package multi-suite benchmarks and submit async Cloud Build shards + Finalizer")
    p_lb.add_argument("--suite-manifest", type=Path, required=True, help="Path to suites.json manifest")
    p_lb.add_argument("--matrix", type=Path, required=True, help="Path to leaderboard matrix JSON")
    p_lb.add_argument("--cloud-project", required=True, help="GCP project ID")
    p_lb.add_argument("--cloud-bucket", required=True, help="GCS bucket")
    p_lb.add_argument("--cloud-region", default=DEFAULT_CLOUD_REGION, help="GCP region")
    p_lb.add_argument("--cloud-registry", default=None, help="Artifact Registry base URI")
    p_lb.add_argument("--cloud-service-account", default=None, help="Optional Cloud Build service account email")
    p_lb.add_argument("--cloud-image-tag", default=None, help="Optional Artifact Registry tag override")
    p_lb.add_argument("--cloud-machine-type", default=DEFAULT_CLOUD_MACHINE_TYPE, help="Cloud Build VM machine type")
    p_lb.add_argument("--cloud-max-parallel", type=int, default=DEFAULT_CLOUD_MAX_PARALLEL, help="Max parallel Cloud Build worker shards (1..50)")
    p_lb.add_argument("--cloud-secret-prefix", default=DEFAULT_SECRET_PREFIX, help="Secret Manager prefix")
    p_lb.add_argument("--trigger-reason", default="manual", help="Trigger reason: cli_upgrade, model_config_change, release, manual")
    p_lb.add_argument("--cloud-finalize-dispatch", default=None, help="GitHub OWNER/REPO for Finalizer repository_dispatch")
    p_lb.add_argument("--litellm-config", type=Path, default=None, help="Optional LiteLLM models YAML to upload to inputs/litellm-models.yaml")
    p_lb.add_argument("--sweep-id", default=None, help="Optional explicit sweep ID")
    p_lb.add_argument("--cloud-dry-run", action="store_true", default=False, help="Validate and stage locally without uploading or submitting")

    # 9. site
    p_site = sub.add_parser(
        "site",
        help="Generate static leaderboard website assets from LeaderboardSnapshot files",
    )
    site_sub = p_site.add_subparsers(dest="site_action", required=True)
    p_site_build = site_sub.add_parser("build", help="Render static GitHub Pages leaderboard site")
    p_site_build.add_argument("--snapshots-dir", type=Path, required=True, help="Directory of LeaderboardSnapshot *.json files")
    p_site_build.add_argument("--output-dir", type=Path, required=True, help="Output static site directory")
    p_site_build.add_argument("--title", default="swe-ai-bench — Cross-Harness Benchmark Leaderboard", help="Optional page title")

    return parser


def _run_monitor(brain_dir: Path | None, limit: int, follow: bool, full: bool = False) -> int:
    import time
    from swe_ai_bench.adapters import (
        _resolve_transcript_file,
        format_transcript_step_line,
        resolve_brain_dirs,
        summarize_brain_conversations,
    )

    max_len = 0 if full else 240
    target_brains = resolve_brain_dirs(brain_dir)
    brains_label = ", ".join(str(p) for p in target_brains)
    summaries = summarize_brain_conversations(brain_dir=brain_dir, limit=limit)
    if not summaries:
        print(f"No conversations found in {brains_label}", flush=True)
        return 0

    print(f"=== Recent Conversations in {brains_label} ===", flush=True)
    for item in summaries:
        cid = item["conversation_id"]
        steps = item["total_steps"]
        last_idx = item["last_step_index"]
        last_type = item["last_type"]
        last_status = item["last_status"]
        tools = item["last_tools"]
        tools_str = f" | tools={tools}" if tools else ""
        print(
            f"  • {cid} | steps={steps:2d} | last=#{last_idx} {last_type} ({last_status}){tools_str}",
            flush=True,
        )
        if item.get("last_thinking"):
            print(f"      💭 Think: {item['last_thinking']}", flush=True)
        if item.get("last_output") and last_type != "USER_INPUT":
            print(f"      💬 Output: {item['last_output']}", flush=True)

    if not follow:
        return 0

    print("\nStreaming live transcript updates (Ctrl+C to stop)...", flush=True)
    # Seed seen_counts across ALL existing valid transcripts in target_brains (not only top-limit summaries)
    seen_counts: dict[str, int] = {}
    for target_brain in target_brains:
        if not target_brain.exists() or not target_brain.is_dir():
            continue
        for child in target_brain.iterdir():
            if not child.is_dir():
                continue
            tpath = _resolve_transcript_file(child)
            if not tpath.exists():
                continue
            conv_key = str(child.resolve())
            try:
                seen_counts[conv_key] = sum(
                    1
                    for ln in tpath.read_text(encoding="utf-8", errors="ignore").splitlines()
                    if ln.strip()
                )
            except Exception:
                seen_counts[conv_key] = 0

    start = time.monotonic()
    try:
        while True:
            for target_brain in target_brains:
                if not target_brain.exists() or not target_brain.is_dir():
                    continue
                for child in target_brain.iterdir():
                    if not child.is_dir():
                        continue
                    tpath = _resolve_transcript_file(child)
                    if not tpath.exists():
                        continue
                    conv_key = str(child.resolve())
                    try:
                        lines = [
                            ln
                            for ln in tpath.read_text(encoding="utf-8", errors="ignore").splitlines()
                            if ln.strip()
                        ]
                        prev = seen_counts.get(conv_key, 0)
                        if len(lines) > prev:
                            elapsed = time.monotonic() - start
                            for new_ln in lines[prev:]:
                                formatted = format_transcript_step_line(
                                    new_ln, conv_id=child.name, elapsed=elapsed, max_text_len=max_len
                                )
                                if formatted:
                                    print(formatted, flush=True)
                            seen_counts[conv_key] = len(lines)
                    except Exception:
                        pass
            time.sleep(0.3)
    except KeyboardInterrupt:
        return 0


def _format_mining_summary(
    summary: MiningSummary,
    repo: Path,
    output: Path,
    dry_run: bool,
) -> str:
    lines: list[str] = []
    if dry_run:
        lines.append(
            f"[DRY RUN] Scanned {summary.scanned_commits} commits; "
            f"would mine {len(summary.selected_summaries)} tasks from {repo}"
        )
    else:
        lines.append(
            f"Mined {len(summary.selected_tasks)} benchmark tasks from {repo} into {output} "
            f"(scanned {summary.scanned_commits} commits)"
        )
    if summary.selected_summaries:
        lines.append("Task ID | SHA | Category | Difficulty | Files/LOC | Verified | Quality | Warnings")
        for item in summary.selected_summaries:
            warn_str = ", ".join(item.warnings) if item.warnings else "-"
            lines.append(
                f"  {item.task_id} | {item.commit_sha[:7]} | {item.category} | {item.difficulty} | "
                f"{item.src_files_count}f/{item.src_lines}L | {item.verified} | {item.prompt_quality} | {warn_str}"
            )
    nonzero_rejects = sorted(
        ((reason, count) for reason, count in summary.rejection_counts.items() if count > 0),
        key=lambda kv: (-kv[1], kv[0]),
    )
    if nonzero_rejects:
        lines.append("Rejections:")
        for reason, count in nonzero_rejects:
            lines.append(f"  - {reason}: {count}")
    if summary.difficulty_quotas is not None:
        lines.append(f"Difficulty quotas: {summary.difficulty_quotas}")
    if summary.sliced_task_count > 0:
        lines.append(f"Sliced shortfall tasks added: {summary.sliced_task_count}")
    if summary.difficulty_shortfalls:
        short_str = ", ".join(f"{k}={v}" for k, v in summary.difficulty_shortfalls.items())
        lines.append(f"Difficulty shortfalls (unmet quota): {short_str}")
    if summary.slicer_warnings:
        lines.append("Slicer warnings:")
        for warn in summary.slicer_warnings:
            lines.append(f"  - {warn}")
    return "\n".join(lines)


def _format_slice_summary(
    summary: SliceSummary, repo: Path, output: Path, dry_run: bool
) -> str:
    lines: list[str] = []
    if dry_run:
        lines.append(
            f"[DRY RUN] Commit {summary.parent_commit[:7]} in {repo} is valid for slicing (output target: {output})"
        )
    else:
        lines.append(
            f"Sliced {len(summary.slices)} task(s) from {summary.parent_commit[:7]} into {output}"
        )
    for sl in summary.slices:
        lines.append(
            f"  {sl.slice_id} | {sl.category} | {sl.difficulty} (effort={sl.effort_score}) | "
            f"{len(sl.src_files)}f/{sl.effective_src_lines}effL | {sl.recommended_timeout_seconds}s"
        )
    if summary.rejected_reasons:
        lines.append("Rejections:")
        for reason, count in sorted(summary.rejected_reasons.items()):
            lines.append(f"  - {reason}: {count}")
    if summary.warnings:
        lines.append("Warnings:")
        for warn in summary.warnings:
            lines.append(f"  - {warn}")
    return "\n".join(lines)


def _format_refine_summary(summary: RefineSummary, dry_run: bool) -> str:
    lines: list[str] = []
    model_display = summary.model or "(dry-run)"
    if dry_run:
        dry_count = sum(1 for item in summary.results if item.status == "dry_run")
        lines.append(
            f"[DRY RUN] Targeted {len(summary.results)} task(s) in {summary.tasks_dir} "
            f"(tool={summary.tool}, model={model_display}; dry_run={dry_count}, "
            f"refined={summary.refined_count}, skipped={summary.skipped_count}, failed={summary.failed_count})"
        )
    else:
        lines.append(
            f"Refined tasks in {summary.tasks_dir} (tool={summary.tool}, model={model_display}): "
            f"refined={summary.refined_count}, skipped={summary.skipped_count}, failed={summary.failed_count}"
        )
    if summary.results:
        lines.append("Task ID | Status | Attempts | Quality | Notes")
        for item in summary.results:
            notes_parts: list[str] = []
            if item.error:
                notes_parts.append(item.error)
            if item.violations:
                notes_parts.append("; ".join(item.violations))
            notes = " | ".join(notes_parts) if notes_parts else "-"
            lines.append(
                f"  {item.task_id} | {item.status} | {item.attempts} | {item.prompt_quality} | {notes}"
            )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.subcommand == "init-task":
        created = init_task_scaffold(args.tasks_dir, args.id, base_commit=args.base_commit)
        print(f"Created benchmark task scaffold at: {created}")
        return 0

    if args.subcommand == "mine-tasks":
        try:
            verify_cmd_tuple: tuple[str, ...] | None = None
            if args.verify_cmd is not None:
                verify_cmd_tuple = tuple(shlex.split(args.verify_cmd))
            mix_tuple = parse_difficulty_mix(args.difficulty_mix)
            cfg = MineConfig(
                max_tasks=args.max_tasks,
                max_commits=args.max_commits,
                rev_range=args.rev_range,
                since=args.since,
                until=args.until,
                history_mode=args.history_mode,
                strategy=args.strategy,
                min_src_lines=args.min_lines,
                max_src_lines=args.max_lines,
                max_src_files=args.max_files,
                max_hunks=args.max_hunks,
                min_test_added_lines=args.min_test_lines,
                max_test_added_lines=args.max_test_lines,
                difficulty_mix=mix_tuple,
                slice_on_shortfall=args.slice_on_shortfall,
                slice_tool=args.slice_tool,
                slice_model=args.slice_model,
                slice_command_template=args.slice_command_template,
                slice_timeout_seconds=args.slice_timeout,
                slice_max_attempts=args.slice_max_attempts,
                slice_max_parents=args.slice_max_parents,
                prompt_hints=args.prompt_hints,
                include_paths=tuple(args.include_path),
                exclude_paths=tuple(args.exclude_path),
                languages=tuple(args.lang),
                allow_mixed_stacks=args.allow_mixed_stacks,
                allow_manifest_changes=args.allow_manifest_changes,
                include_noise_commits=args.include_noise,
                auto_test_cmd=args.auto_test_cmd,
                verify=args.verify,
                verify_cmd=verify_cmd_tuple,
                verify_timeout=args.verify_timeout,
                dry_run=args.dry_run,
                overwrite=args.overwrite,
                require_ready=args.require_ready,
            )
            if args.refine_prompts:
                pre_refine_cfg = RefineConfig(
                    tool=args.refine_tool,
                    model=args.refine_model,
                    command_template=args.refine_command_template,
                    only_needs_review=False,
                    timeout_seconds=args.refine_timeout,
                    max_retries=args.refine_max_retries,
                    dry_run=args.dry_run,
                    fail_on_error=True,
                )
                validate_refine_options(pre_refine_cfg)
            miner = GitTaskMiner(args.repo)
            summary = miner.mine_tasks_with_summary(output_dir=args.output, config=cfg)
        except (FileNotFoundError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        print(_format_mining_summary(summary, args.repo, args.output, dry_run=args.dry_run))
        if args.refine_prompts and not args.dry_run:
            ids_to_refine = tuple(
                s.task_id for s in summary.selected_summaries if s.task_origin != "sliced_commit"
            )
            if ids_to_refine:
                try:
                    refine_cfg = RefineConfig(
                        tool=args.refine_tool,
                        model=args.refine_model,
                        command_template=args.refine_command_template,
                        only_needs_review=False,
                        task_ids=ids_to_refine,
                        timeout_seconds=args.refine_timeout,
                        max_retries=args.refine_max_retries,
                        dry_run=False,
                        fail_on_error=True,
                    )
                    refine_summary = TaskPromptRefiner().refine_tasks(args.output, refine_cfg)
                except (FileNotFoundError, ValueError) as exc:
                    print(f"Error: {exc}", file=sys.stderr)
                    return 2
                print(_format_refine_summary(refine_summary, dry_run=False))
                if refine_summary.failed_count >= 1 or (
                    refine_summary.attempted_count > 0 and refine_summary.refined_count == 0
                ):
                    print(
                        f"Error: prompt refinement failed for {refine_summary.failed_count} mined task(s) (fail-closed).",
                        file=sys.stderr,
                    )
                    return 1
        return 0

    if args.subcommand == "run":
        try:
            matrix = _load_matrix_file(args.matrix)
            pricing_overrides = _load_pricing_file(args.pricing)
            if args.timeout != "auto" and (
                isinstance(args.timeout, bool)
                or not isinstance(args.timeout, int)
                or args.timeout < 1
                or args.timeout > 86400
            ):
                raise ValueError("--timeout must be an integer between 1 and 86400, or 'auto'.")
            if args.repeats < 1 or args.repeats > 100:
                raise ValueError("--repeats must be an integer between 1 and 100.")
            if args.concurrency < 1 or args.concurrency > 64:
                raise ValueError("--concurrency must be an integer between 1 and 64.")
            try:
                test_cmd = shlex.split(args.test_cmd)
            except ValueError as exc:
                raise ValueError(f"Invalid --test-cmd syntax: {exc}") from exc
            if not test_cmd or not test_cmd[0].strip():
                raise ValueError("--test-cmd must be a non-empty command.")
            lint_cmd: list[str] | None = None
            if args.lint_cmd is not None:
                try:
                    lint_cmd = shlex.split(args.lint_cmd)
                except ValueError as exc:
                    raise ValueError(f"Invalid --lint-cmd syntax: {exc}") from exc
                if not lint_cmd or not lint_cmd[0].strip():
                    raise ValueError("--lint-cmd must be a non-empty command when provided.")
        except (FileNotFoundError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        tasks = TaskLoader.load_tasks(args.tasks_dir)
        if not tasks:
            print(f"No tasks found in {args.tasks_dir}. Mining tasks from {args.repo} automatically...")
            tasks = GitTaskMiner(args.repo).mine_tasks(output_dir=args.tasks_dir, max_tasks=5)
        needs_review = assess_suite_readiness(tasks)
        if needs_review:
            readiness_msg = format_readiness_warning(needs_review, args.tasks_dir)
            if args.strict_tasks:
                print(f"Error: {readiness_msg}", file=sys.stderr)
                return 2
            print(f"[Warning] {readiness_msg}", file=sys.stderr)

        if args.backend == "cloud-build":
            try:
                return run_cloud_build(
                    repo_path=args.repo,
                    tasks_dir=args.tasks_dir,
                    tasks=tasks,
                    matrix=matrix,
                    output_dir=args.output_dir,
                    test_cmd=test_cmd,
                    lint_cmd=lint_cmd,
                    timeout_seconds=args.timeout,
                    repeats=args.repeats,
                    concurrency=args.concurrency,
                    pricing_overrides=pricing_overrides,
                    sandbox_isolation=args.sandbox_isolation,
                    strict_tasks=args.strict_tasks,
                    isolate_global_config=args.isolate_global_config,
                    cloud_project=args.cloud_project,
                    cloud_region=args.cloud_region,
                    cloud_bucket=args.cloud_bucket,
                    cloud_registry=args.cloud_registry,
                    cloud_service_account=args.cloud_service_account,
                    cloud_machine_type=args.cloud_machine_type,
                    cloud_max_parallel=args.cloud_max_parallel,
                    cloud_secret_prefix=args.cloud_secret_prefix,
                    cloud_base_image=args.cloud_base_image,
                    cloud_image_tag=args.cloud_image_tag,
                    cloud_finalize_dispatch=args.cloud_finalize_dispatch,
                    cloud_hybrid_local=list(args.cloud_hybrid_local),
                    cloud_artifacts=args.cloud_artifacts,
                    cloud_dry_run=args.cloud_dry_run,
                    cloud_wait=args.cloud_wait,
                    sweep_id=args.sweep_id,
                )
            except (CloudValidationError, SchemaValidationError, FileNotFoundError, ValueError) as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 2
            except CloudRuntimeError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 1

        try:
            orchestrator = BenchmarkOrchestrator(
                repo_path=args.repo,
                tasks=tasks,
                matrix=matrix,
                output_dir=args.output_dir,
                test_cmd=test_cmd,
                lint_cmd=lint_cmd,
                timeout_seconds=args.timeout,
                tasks_dir=args.tasks_dir,
                repeats=args.repeats,
                concurrency=args.concurrency,
                pricing_overrides=pricing_overrides,
                sandbox_isolation=args.sandbox_isolation,
                strict_tasks=args.strict_tasks,
                isolate_global_config=args.isolate_global_config,
            )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        records = orchestrator.run_all()
        print(
            f"Completed {len(records)} benchmark runs. Reports generated in {args.output_dir} "
            f"(results.jsonl, report.md, report.html)"
        )
        return 0

    if args.subcommand == "report":
        rescore_requested = bool(args.rescore or args.estimate_unmeasured_cache_writes)
        if args.pricing is not None and not rescore_requested:
            print(
                "Error: --pricing on 'report' requires --rescore or --estimate-unmeasured-cache-writes.",
                file=sys.stderr,
            )
            return 2
        if rescore_requested and (args.output_dir / "results.jsonl").resolve() == args.input.resolve():
            print(
                "Error: --rescore cannot overwrite --input results.jsonl in place; specify a distinct --output-dir.",
                file=sys.stderr,
            )
            return 2
        try:
            pricing_catalog = _load_pricing_file(args.pricing) if args.pricing is not None else None
        except (FileNotFoundError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        records = load_records_from_jsonl(args.input)
        if rescore_requested:
            records = rescore_records(
                records,
                archive_root=args.input.parent,
                custom_pricing_catalog=pricing_catalog,
                estimate_unmeasured_cache_writes=args.estimate_unmeasured_cache_writes,
                cache_write_ttl=args.cache_write_ttl,
            )
        task_catalog = load_task_catalog(args.tasks_dir)
        paths = generate_reports(records, args.output_dir, task_catalog=task_catalog)
        print(f"Regenerated reports: {paths['markdown']} and {paths['html']}")
        return 0

    if args.subcommand == "monitor":
        return _run_monitor(
            brain_dir=args.brain_dir, limit=args.limit, follow=args.follow, full=args.full
        )

    if args.subcommand == "refine-tasks":
        try:
            cfg = RefineConfig(
                tool=args.tool,
                model=args.model,
                command_template=args.command_template,
                argv=tuple(args.argv) if args.argv is not None else None,
                only_needs_review=args.only_needs_review,
                task_ids=tuple(args.task_id),
                timeout_seconds=args.timeout,
                max_retries=args.max_retries,
                dry_run=args.dry_run,
                fail_on_error=args.fail_on_error,
            )
            summary = TaskPromptRefiner().refine_tasks(args.tasks_dir, cfg)
        except (FileNotFoundError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        print(_format_refine_summary(summary, dry_run=args.dry_run))
        if args.dry_run or summary.attempted_count == 0:
            return 0
        if args.fail_on_error and summary.failed_count >= 1:
            return 1
        if summary.attempted_count > 0 and summary.refined_count == 0:
            return 1
        return 0

    if args.subcommand == "slice-tasks":
        try:
            ref = args.commit.strip()
            if not ref or ref.startswith("-") or any(ch.isspace() for ch in ref) or "\x00" in ref:
                raise ValueError(f"Invalid --commit ref {args.commit!r}.")
            slice_verify_cmd: tuple[str, ...] | None = None
            if args.verify_cmd is not None:
                slice_verify_cmd = tuple(shlex.split(args.verify_cmd))
            target_tiers = (
                ("Easy", "Medium")
                if args.target_difficulty == "auto"
                else (str(args.target_difficulty),)
            )
            scfg = SliceConfig(
                tool=args.tool,
                model=args.model,
                command_template=args.command_template,
                timeout_seconds=args.timeout,
                max_attempts=args.max_attempts,
                max_slices_per_commit=args.max_slices,
                target_difficulties=target_tiers,
                verify_cmd=slice_verify_cmd,
                verify_timeout=args.verify_timeout,
                dry_run=args.dry_run,
                overwrite=args.overwrite,
            )
            validate_slice_config(scfg, args.repo)
        except (FileNotFoundError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

        try:
            summary = CommitSlicer(args.repo).slice_commit(
                args.commit,
                args.output,
                scfg,
            )
        except Exception as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        print(_format_slice_summary(summary, args.repo, args.output, dry_run=args.dry_run))
        if args.dry_run:
            return 0
        if not summary.slices:
            return 1
        return 0

    if args.subcommand == "cloud":
        try:
            if args.cloud_command == "auth":
                if args.auth_command == "set":
                    return cloud_auth_set(
                        harness=args.harness,
                        mode=args.mode,
                        cloud_project=args.cloud_project,
                        from_env=list(args.from_env),
                        from_file=list(args.from_file),
                        from_home=args.from_home,
                        use_stdin=args.stdin,
                        vertex_region=args.vertex_region,
                        cloud_service_account=args.cloud_service_account,
                        secret_name=args.secret_name,
                    )
                if args.auth_command == "check":
                    return cloud_auth_check(
                        harness=args.harness,
                        cloud_project=args.cloud_project,
                        cloud_service_account=args.cloud_service_account,
                        secret_prefix=args.secret_prefix,
                        secret_name=args.secret_name,
                    )
                if args.auth_command == "revoke":
                    return cloud_auth_revoke(
                        harness=args.harness,
                        cloud_project=args.cloud_project,
                        secret_name=args.secret_name,
                    )
            if args.cloud_command == "prebake":
                return cloud_prebake(
                    cloud_project=args.cloud_project,
                    cloud_region=args.cloud_region,
                    cloud_bucket=args.cloud_bucket,
                    cloud_registry=args.cloud_registry,
                    harness=args.harness,
                    target_dockerfile=args.target_dockerfile,
                    image_tag=args.image_tag,
                    promote_latest=args.promote_latest,
                )
            if args.cloud_command == "status":
                return cloud_status(
                    sweep_id=args.sweep_id,
                    cloud_bucket=args.cloud_bucket,
                    shard=args.shard,
                    cloud_project=args.cloud_project,
                    cloud_region=args.cloud_region,
                    follow=args.follow,
                    poll_seconds=args.poll_seconds,
                )
            if args.cloud_command == "merge":
                return cloud_merge(
                    sweep_id=args.sweep_id,
                    cloud_bucket=args.cloud_bucket,
                    output_dir=args.output_dir,
                    tasks_dir=args.tasks_dir,
                    include_artifacts=args.include_artifacts,
                )
            if args.cloud_command == "leaderboard-run":
                lb_matrix = _load_matrix_file(args.matrix)
                return cloud_leaderboard_run(
                    suite_manifest=args.suite_manifest,
                    matrix=lb_matrix,
                    cloud_project=args.cloud_project,
                    cloud_bucket=args.cloud_bucket,
                    cloud_region=args.cloud_region,
                    cloud_registry=args.cloud_registry,
                    cloud_service_account=args.cloud_service_account,
                    cloud_image_tag=args.cloud_image_tag,
                    cloud_machine_type=args.cloud_machine_type,
                    cloud_max_parallel=args.cloud_max_parallel,
                    cloud_secret_prefix=args.cloud_secret_prefix,
                    trigger_reason=args.trigger_reason,
                    cloud_finalize_dispatch=args.cloud_finalize_dispatch,
                    litellm_config=args.litellm_config,
                    sweep_id=args.sweep_id,
                    cloud_dry_run=args.cloud_dry_run,
                )
        except (CloudValidationError, SchemaValidationError, FileNotFoundError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        except CloudRuntimeError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

    if args.subcommand == "site":
        from swe_ai_bench.site import SiteBuildError, build_site

        if args.site_action == "build":
            try:
                site_res = build_site(
                    snapshots_dir=args.snapshots_dir,
                    output_dir=args.output_dir,
                    title=args.title,
                )
            except (SiteBuildError, SchemaValidationError, ValueError) as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 2
            except OSError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 1
            print(
                f"Built leaderboard site ({site_res.snapshot_count} snapshot(s), "
                f"latest={site_res.latest_sweep_id}) -> {site_res.output_dir}"
            )
            return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
