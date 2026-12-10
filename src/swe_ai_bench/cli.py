"""Command-line interface for swe-ai-bench."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import shlex
import sys

from swe_ai_bench.miner import GitTaskMiner, TaskLoader, init_task_scaffold
from swe_ai_bench.models import MatrixEntry
from swe_ai_bench.report import generate_reports, load_records_from_jsonl, load_task_catalog
from swe_ai_bench.runner import BenchmarkOrchestrator


DEFAULT_MATRIX = [
    MatrixEntry(tool="antigravity", model="opus-5.5-high"),
    MatrixEntry(tool="antigravity", model="gemini-4-neon-high"),
    MatrixEntry(tool="claude-code", model="claude-opus-5-5"),
]

_ALLOWED_MATRIX_KEYS = frozenset({"tool", "model", "command_template", "env"})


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
        if not isinstance(tool, str) or not tool.strip():
            raise ValueError(f"Matrix entry #{idx} in {matrix_path} requires a non-empty string 'tool'.")
        if not isinstance(model, str) or not model.strip():
            raise ValueError(f"Matrix entry #{idx} in {matrix_path} requires a non-empty string 'model'.")
        cmd_tmpl = item.get("command_template")
        if cmd_tmpl is not None:
            if not isinstance(cmd_tmpl, str) or not cmd_tmpl.strip():
                raise ValueError(
                    f"Matrix entry #{idx} in {matrix_path} has invalid 'command_template' (must be null or non-empty string)."
                )
            cmd_tmpl = cmd_tmpl.strip()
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
        entries.append(
            MatrixEntry(
                tool=tool.strip(),
                model=model.strip(),
                command_template=cmd_tmpl,
                env=env_map,
            )
        )
    return entries


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="swe-ai-bench",
        description="Universal Automated SWE AI Benchmark Harness (Model-vs-Model & Cross-Tool)",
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
    p_run.add_argument("--timeout", type=int, default=300, help="Per-run timeout in seconds")

    # 4. report
    p_rep = sub.add_parser("report", help="Regenerate Markdown & HTML reports from results.jsonl")
    p_rep.add_argument("--input", type=Path, required=True, help="Path to results.jsonl")
    p_rep.add_argument("--output-dir", type=Path, required=True, help="Output directory for reports")
    p_rep.add_argument("--tasks-dir", type=Path, default=None, help="Optional tasks directory for meta.json lookup")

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


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.subcommand == "init-task":
        created = init_task_scaffold(args.tasks_dir, args.id, base_commit=args.base_commit)
        print(f"Created benchmark task scaffold at: {created}")
        return 0

    if args.subcommand == "mine-tasks":
        miner = GitTaskMiner(args.repo)
        mined = miner.mine_tasks(output_dir=args.output, max_tasks=args.max_tasks)
        print(f"Mined {len(mined)} benchmark tasks from {args.repo} into {args.output}")
        return 0

    if args.subcommand == "run":
        try:
            matrix = _load_matrix_file(args.matrix)
        except (FileNotFoundError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        tasks = TaskLoader.load_tasks(args.tasks_dir)
        if not tasks:
            print(f"No tasks found in {args.tasks_dir}. Mining tasks from {args.repo} automatically...")
            tasks = GitTaskMiner(args.repo).mine_tasks(output_dir=args.tasks_dir, max_tasks=5)
        orchestrator = BenchmarkOrchestrator(
            repo_path=args.repo,
            tasks=tasks,
            matrix=matrix,
            output_dir=args.output_dir,
            test_cmd=shlex.split(args.test_cmd),
            lint_cmd=shlex.split(args.lint_cmd) if args.lint_cmd else None,
            timeout_seconds=args.timeout,
            tasks_dir=args.tasks_dir,
        )
        records = orchestrator.run_all()
        print(
            f"Completed {len(records)} benchmark runs. Reports generated in {args.output_dir} "
            f"(results.jsonl, report.md, report.html)"
        )
        return 0

    if args.subcommand == "report":
        records = load_records_from_jsonl(args.input)
        task_catalog = load_task_catalog(args.tasks_dir)
        paths = generate_reports(records, args.output_dir, task_catalog=task_catalog)
        print(f"Regenerated reports: {paths['markdown']} and {paths['html']}")
        return 0

    if args.subcommand == "monitor":
        return _run_monitor(
            brain_dir=args.brain_dir, limit=args.limit, follow=args.follow, full=args.full
        )

    return 1


if __name__ == "__main__":
    sys.exit(main())
