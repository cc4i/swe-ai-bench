"""Benchmark Matrix Orchestrator implementing Snapshot-Patch-Verify over Git worktrees."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import subprocess

from swe_ai_bench.adapters import create_adapter
from swe_ai_bench.models import (
    BenchmarkRunRecord,
    CorrectnessMetrics,
    EconomicsMetrics,
    EfficiencyMetrics,
    HygieneMetrics,
    MatrixEntry,
    RunMeta,
    TaskSpec,
)
from swe_ai_bench.report import generate_reports, load_task_catalog
from swe_ai_bench.sandbox import WorktreeSandbox
from swe_ai_bench.telemetry import (
    calculate_diff_churn_score,
    detect_dependency_hallucinations,
    parse_agent_telemetry,
    parse_test_runner_output,
)


class BenchmarkOrchestrator:
    """Executes the (Tool x Model x Task) benchmark matrix against a target Git repository."""

    def __init__(
        self,
        repo_path: Path,
        tasks: list[TaskSpec],
        matrix: list[MatrixEntry],
        output_dir: Path,
        test_cmd: list[str] | None = None,
        lint_cmd: list[str] | None = None,
        timeout_seconds: int = 300,
        tasks_dir: Path | None = None,
    ) -> None:
        self.repo_path = repo_path.resolve()
        self.tasks = tasks
        self.matrix = matrix
        self.output_dir = output_dir.resolve()
        self.test_cmd = test_cmd or ["python3", "-m", "unittest", "discover", "tests", "-v"]
        self.lint_cmd = lint_cmd
        self.timeout_seconds = timeout_seconds
        self.tasks_dir = tasks_dir

    def _run_command_in_worktree(self, worktree_path: Path, cmd: list[str]) -> tuple[int, str]:
        import os

        env = os.environ.copy()
        wt_paths: list[str] = []
        src_dir = worktree_path / "src"
        if src_dir.is_dir():
            wt_paths.append(str(src_dir))
        wt_paths.append(str(worktree_path))
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = ":".join(wt_paths + ([existing_pp] if existing_pp else []))
        venv_dir = worktree_path / ".venv"
        venv_bin = venv_dir / "bin"
        if venv_bin.is_dir():
            env["VIRTUAL_ENV"] = str(venv_dir)
            existing_path = env.get("PATH", "")
            env["PATH"] = (
                f"{venv_bin}{os.pathsep}{existing_path}" if existing_path else str(venv_bin)
            )
        try:
            proc = subprocess.run(
                cmd,
                cwd=worktree_path,
                env=env,
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
            )
            return proc.returncode, f"{proc.stdout}\n{proc.stderr}"
        except Exception as exc:
            return 1, str(exc)

    def _write_live_status(
        self,
        records: list[BenchmarkRunRecord],
        active_task: TaskSpec | None,
        active_entry: MatrixEntry | None,
        active_idx: int,
        total_runs: int,
        elapsed: float,
        active_steps: int,
        recent_step_logs: list[str],
    ) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        status_path = self.output_dir / "LIVE_STATUS.md"
        done_count = len(records)
        pct = (done_count / total_runs * 100.0) if total_runs > 0 else 0.0
        filled = int(round((done_count / max(1, total_runs)) * 12))
        bar = "█" * filled + "░" * max(0, 12 - filled)
        now_str = datetime.now().strftime("%H:%M:%S")

        rec_map: dict[tuple[str, str, str], BenchmarkRunRecord] = {}
        for r in records:
            rec_map[(r.meta.task, r.meta.tool, r.meta.model)] = r

        lines = [
            "# 📡 Live Benchmark Progress (`LIVE_STATUS.md`)",
            "",
            f"**Last Updated**: `{now_str}` | **Overall Progress**: `[{bar}] {done_count}/{total_runs} runs ({pct:.1f}%)`",
            "",
        ]
        if active_task and active_entry:
            lines.extend(
                [
                    "## 🔄 Currently Running",
                    f"- **Run**: `[{active_idx}/{total_runs}]`",
                    f"- **Task**: `{active_task.task_id}`",
                    f"- **Tool / Model**: `{active_entry.tool}` / **`{active_entry.model}`**",
                    f"- **Elapsed Time**: `{elapsed:.1f}s` (Timeout: `{self.timeout_seconds}s`)",
                    f"- **Conversation Steps**: `{active_steps}`",
                    "",
                ]
            )
        else:
            lines.extend(
                [
                    "## ✅ All Benchmark Runs Completed!",
                    "",
                ]
            )

        lines.extend(
            [
                f"## 📊 {len(self.tasks)}-Task × {len(self.matrix)}-Model Status Board",
                "",
                "| # | Task ID | Tool | Model | Status | Elapsed / Latency | Steps / Turns | Diff (+ / -) | Cost |",
                "| :---: | :--- | :--- | :--- | :--- | :---: | :---: | :---: | :---: |",
            ]
        )

        row_num = 1
        for t in self.tasks:
            for m in self.matrix:
                key = (t.task_id, m.tool, m.model)
                if key in rec_map:
                    rec = rec_map[key]
                    st = "✅ **PASS**" if rec.correctness.pass_at_1 else "❌ **FAIL**"
                    lat = f"{rec.economics.wall_clock_seconds:.1f}s"
                    turns = f"{rec.efficiency.total_turns}"
                    diff_s = f"+{rec.hygiene.lines_added}/-{rec.hygiene.lines_deleted} ({rec.hygiene.diff_churn_score}x)"
                    cost_s = f"${rec.economics.estimated_cost_usd:.4f}"
                elif (
                    active_task is not None
                    and active_entry is not None
                    and t.task_id == active_task.task_id
                    and m.tool == active_entry.tool
                    and m.model == active_entry.model
                ):
                    st = f"🔄 **RUNNING** ({elapsed:.0f}s)"
                    lat = f"{elapsed:.1f}s..."
                    turns = f"{active_steps} steps"
                    diff_s = "..."
                    cost_s = "..."
                else:
                    st = "⏳ PENDING"
                    lat = "-"
                    turns = "-"
                    diff_s = "-"
                    cost_s = "-"
                lines.append(
                    f"| {row_num} | `{t.task_id}` | `{m.tool}` | `{m.model}` | {st} | {lat} | {turns} | {diff_s} | {cost_s} |"
                )
                row_num += 1

        lines.extend(
            [
                "",
                "## 🧠 Live Agent Conversation Stream (Latest Steps, Thinking & Output)",
                "",
                "```text",
            ]
        )
        if recent_step_logs:
            lines.extend(recent_step_logs[-20:])
        else:
            lines.append("Waiting for first conversation step...")
        lines.extend(["```", ""])

        status_path.write_text("\n".join(lines), encoding="utf-8")

    def evaluate_single_run(
        self,
        task: TaskSpec,
        entry: MatrixEntry,
        step_callback: object = None,
    ) -> BenchmarkRunRecord:
        adapter = create_adapter(entry)
        run_id = f"{entry.tool}-{entry.model}-{task.task_id}".replace("/", "_")
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        with WorktreeSandbox(self.repo_path, task.base_commit) as sandbox:
            # 1. Execute agent in isolated worktree
            exec_res = adapter.execute(
                worktree_path=sandbox.worktree_path,
                prompt=task.prompt,
                model=entry.model,
                timeout_seconds=self.timeout_seconds,
                extra_env=entry.env,
                step_callback=step_callback,
            )

            # 2. Measure Git diff churn BEFORE applying test_patch.diff
            diff_stats = sandbox.capture_diff_stats()
            lines_added = diff_stats["lines_added"]
            lines_deleted = diff_stats["lines_deleted"]
            edited_files = diff_stats["edited_files"]
            raw_diff = diff_stats["raw_diff"]

            # 3. Optional linter check
            linter_warnings = 0
            if self.lint_cmd:
                l_code, l_out = self._run_command_in_worktree(sandbox.worktree_path, self.lint_cmd)
                if l_code != 0:
                    linter_warnings = max(1, len([ln for ln in l_out.splitlines() if ln.strip()]))

            # 4. Apply hidden ground-truth verification test patch
            sandbox.apply_patch(task.test_patch_path)

            # 5. Run verification test suite (per-task override if defined, else runner default)
            effective_test_cmd = task.test_cmd or self.test_cmd
            v_code, v_out = self._run_command_in_worktree(sandbox.worktree_path, effective_test_cmd)
            tests_passed, tests_failed = parse_test_runner_output(v_out, exit_code=v_code)
            pass_at_1 = (v_code == 0) and (
                not exec_res["timed_out"]
                or ((lines_added + lines_deleted > 0) and tests_passed > 0 and tests_failed == 0)
            )

            # 6. Compute 4-layer metrics
            parsed_telemetry = parse_agent_telemetry(
                stdout=exec_res["stdout"],
                stderr=exec_res["stderr"],
                edited_files=edited_files,
                relevant_files=task.relevant_files,
                model=entry.model,
                prompt_text=task.prompt,
                transcript_path=exec_res.get("transcript_path"),
                worktree_path=sandbox.worktree_path,
            )
            churn_score = calculate_diff_churn_score(
                lines_added=lines_added,
                lines_deleted=lines_deleted,
                ground_truth_lines_changed=task.ground_truth_lines_changed,
            )
            dep_hallucinations = detect_dependency_hallucinations(
                diff_text=raw_diff, stdout=exec_res["stdout"]
            )

            return BenchmarkRunRecord(
                benchmark_run_id=run_id,
                timestamp=timestamp,
                meta=RunMeta(
                    repo_path=str(self.repo_path),
                    base_commit=task.base_commit,
                    task=task.task_id,
                    tool=entry.tool,
                    model=entry.model,
                ),
                correctness=CorrectnessMetrics(
                    pass_at_1=pass_at_1,
                    tests_passed=tests_passed,
                    tests_failed=tests_failed,
                    regression_delta=max(0, tests_failed - (0 if pass_at_1 else 1)),
                    verification_exit_code=v_code,
                ),
                efficiency=EfficiencyMetrics(
                    total_turns=parsed_telemetry["total_turns"],
                    patch_application_failures=parsed_telemetry["patch_application_failures"],
                    files_inspected=parsed_telemetry["files_inspected"],
                    files_edited=parsed_telemetry["files_edited"],
                    file_relevance_precision=parsed_telemetry["file_relevance_precision"],
                    error_self_correction_ratio=parsed_telemetry["error_self_correction_ratio"],
                ),
                economics=EconomicsMetrics(
                    prompt_tokens=parsed_telemetry["prompt_tokens"],
                    completion_tokens=parsed_telemetry["completion_tokens"],
                    token_in_out_ratio=parsed_telemetry["token_in_out_ratio"],
                    wall_clock_seconds=exec_res["wall_clock_seconds"],
                    timed_out=exec_res["timed_out"],
                    estimated_cost_usd=parsed_telemetry["estimated_cost_usd"],
                ),
                hygiene=HygieneMetrics(
                    lines_added=lines_added,
                    lines_deleted=lines_deleted,
                    ground_truth_lines_changed=task.ground_truth_lines_changed,
                    diff_churn_score=churn_score,
                    dependency_hallucination_count=dep_hallucinations,
                    new_linter_warnings=linter_warnings,
                ),
            )

    def run_all(self) -> list[BenchmarkRunRecord]:
        from swe_ai_bench.report import load_records_from_jsonl

        self.output_dir.mkdir(parents=True, exist_ok=True)
        live_log_path = self.output_dir / "live.log"
        jsonl_path = self.output_dir / "results.jsonl"
        records: list[BenchmarkRunRecord] = (
            load_records_from_jsonl(jsonl_path) if jsonl_path.exists() else []
        )
        completed_keys = {(r.meta.task, r.meta.tool, r.meta.model) for r in records}
        total_runs = len(self.tasks) * len(self.matrix)
        task_catalog = load_task_catalog(self.tasks_dir)
        idx = 1
        recent_step_logs: list[str] = []

        for task in self.tasks:
            for entry in self.matrix:
                if (task.task_id, entry.tool, entry.model) in completed_keys:
                    skip_msg = f"[{idx}/{total_runs}] Completed (cached): task={task.task_id} | tool={entry.tool} | model={entry.model}"
                    print(skip_msg, flush=True)
                    recent_step_logs.append(skip_msg)
                    idx += 1
                    continue
                start_banner = (
                    f"[{idx}/{total_runs}] Starting: task={task.task_id} | tool={entry.tool} | model={entry.model} ..."
                )
                print(start_banner, flush=True)
                recent_step_logs.append(start_banner)
                with live_log_path.open("a", encoding="utf-8") as lf:
                    lf.write(start_banner + "\n")

                self._write_live_status(
                    records=records,
                    active_task=task,
                    active_entry=entry,
                    active_idx=idx,
                    total_runs=total_runs,
                    elapsed=0.0,
                    active_steps=0,
                    recent_step_logs=recent_step_logs,
                )

                def _on_step(formatted_line: str | None, elapsed: float, active_steps: int) -> None:
                    if formatted_line:
                        recent_step_logs.append(formatted_line)
                        with live_log_path.open("a", encoding="utf-8") as lf:
                            lf.write(formatted_line + "\n")
                    self._write_live_status(
                        records=records,
                        active_task=task,
                        active_entry=entry,
                        active_idx=idx,
                        total_runs=total_runs,
                        elapsed=elapsed,
                        active_steps=active_steps,
                        recent_step_logs=recent_step_logs,
                    )

                rec = self.evaluate_single_run(task=task, entry=entry, step_callback=_on_step)
                records.append(rec)
                outcome = "PASS" if rec.correctness.pass_at_1 else "FAIL"
                finish_banner = (
                    f"[{idx}/{total_runs}] Finished: {outcome} | time={rec.economics.wall_clock_seconds}s | "
                    f"turns={rec.efficiency.total_turns} | tokens={rec.economics.prompt_tokens}/{rec.economics.completion_tokens} | "
                    f"diff=+{rec.hygiene.lines_added}/-{rec.hygiene.lines_deleted} ({rec.hygiene.diff_churn_score}x) | "
                    f"cost=${rec.economics.estimated_cost_usd:.4f}"
                )
                print(finish_banner, flush=True)
                recent_step_logs.append(finish_banner)
                with live_log_path.open("a", encoding="utf-8") as lf:
                    lf.write(finish_banner + "\n\n")

                generate_reports(
                    records=records,
                    output_dir=self.output_dir,
                    task_catalog=task_catalog,
                )
                self._write_live_status(
                    records=records,
                    active_task=None,
                    active_entry=None,
                    active_idx=idx,
                    total_runs=total_runs,
                    elapsed=0.0,
                    active_steps=0,
                    recent_step_logs=recent_step_logs,
                )
                idx += 1
        return records
