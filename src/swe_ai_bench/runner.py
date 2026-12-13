"""Benchmark Matrix Orchestrator implementing Snapshot-Patch-Verify with baselines, forensics, repeats, and parallelism."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import threading
from typing import Any

from swe_ai_bench.adapters import create_adapter
from swe_ai_bench.miner import (
    DIFFICULTY_TIMEOUT_SECONDS,
    _is_test_path,
    assess_suite_readiness,
    classify_changed_path,
    format_readiness_warning,
)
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
from swe_ai_bench.report import (
    _atomic_write_text,
    generate_reports,
    load_records_from_jsonl,
    load_task_catalog,
)
from swe_ai_bench.sandbox import (
    SANDBOX_ISOLATION_MODES,
    WorktreeSandbox,
    _extract_patch_reset_targets,
    detect_active_user_hooks,
    run_command_in_worktree,
)
from swe_ai_bench.telemetry import (
    calculate_diff_churn_score,
    detect_dependency_hallucinations,
    detect_verification_env_error,
    parse_agent_telemetry,
    parse_test_runner_details,
    resolve_model_cache_write_1h_rate,
    resolve_model_pricing,
)


HARNESS_SCHEMA_VERSION = "2026-12-12.v1.6"

HARNESS_CONSTRAINTS_TEMPLATE = (
    "## Benchmark Execution Constraints\n"
    "- Hard wall-clock limit: {timeout_seconds} seconds. Work still running at the limit is discarded "
    "and the run is scored as a failure.\n"
    "- Autonomous benchmark mode: implement the change directly without waiting for human confirmation "
    "or creating/updating workflow artifacts (intents, specs, plans, roadmaps, index/feature-map docs, "
    "git branches, commits, or PRs), even if repository instructions (AGENTS.md, CLAUDE.md, or agent rule files) "
    "require them. Follow only repository code-architecture, safety, and coding-style rules.\n"
    "- Verify with targeted tests only: run the specific test files or test IDs that cover your change. "
    "Do not run the full test suite, repository-wide type checks, or repository-wide linters, "
    "even if repository documentation asks for them.\n"
    "- Tool & turn efficiency: batch independent read-only shell/grep/file-read calls in parallel "
    "(multiple tool calls per turn, never serializing single reads across turns); inspect generous file "
    "slices (300-600 lines) rather than narrow chunks and never re-read line ranges already shown in context; "
    "complete initial discovery in 2-4 turns before editing and skip peripheral packages unless a compile or test "
    "failure points there.\n"
    "- Do not create new test files, add new test functions, or edit existing test files unless the task prompt "
    "explicitly requires test edits; hidden verification tests are applied after you exit.\n"
    "- Run every command in the foreground. Do not start background or long-running processes.\n"
    "- Stop as soon as the targeted tests pass."
)

_NON_CACHEABLE_FAILURES = frozenset({"cli_missing", "verification_error"})


def build_agent_prompt(task_prompt: str, timeout_seconds: int) -> str:
    """Task prompt followed by the harness execution-constraints block."""
    constraints = HARNESS_CONSTRAINTS_TEMPLATE.format(timeout_seconds=timeout_seconds)
    return f"{task_prompt.rstrip()}\n\n{constraints}\n"


def _make_safe_run_id(config_id: str, task_id: str, trial_index: int) -> str:
    raw = f"{config_id}-{task_id}-t{trial_index}"
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", raw).strip(".")
    base = (cleaned or "run")[:140].strip(".") or "run"
    digest = hashlib.sha256(f"{config_id}|{task_id}|{trial_index}".encode("utf-8")).hexdigest()[:8]
    return f"{base}-{digest}"


def _compute_regression_and_f2p_p2p(
    baseline: dict[str, Any] | None,
    run_details: dict[str, Any],
    v_code: int,
) -> tuple[int, int, int, int, int]:
    """Return (regression_delta, f2p_passed, f2p_total, p2p_passed, p2p_total)."""
    if baseline is None:
        return (0, 0, 0, 0, 0)

    b_passed_n = int(baseline.get("tests_passed", 0))
    b_failed_n = int(baseline.get("tests_failed", 0))
    b_passed_list = list(baseline.get("passed_tests") or [])
    b_failed_list = list(baseline.get("failed_tests") or [])

    r_passed_n = int(run_details.get("tests_passed", 0))
    r_failed_n = int(run_details.get("tests_failed", 0))
    r_passed_list = list(run_details.get("passed_tests") or [])

    node_complete = (
        (b_passed_n == 0 or len(b_passed_list) == b_passed_n)
        and (r_passed_n == 0 or len(r_passed_list) == r_passed_n)
        and (bool(b_passed_list) or bool(b_failed_list))
    )
    if node_complete:
        p2p_set = set(b_passed_list)
        f2p_set = set(b_failed_list)
        run_passed_set = set(r_passed_list)
        regression_delta = len(p2p_set - run_passed_set)
        return (
            regression_delta,
            len(f2p_set & run_passed_set),
            len(f2p_set),
            len(p2p_set & run_passed_set),
            len(p2p_set),
        )

    regression_delta = max(0, b_passed_n - r_passed_n)
    p2p_total = b_passed_n
    p2p_passed = min(b_passed_n, r_passed_n)
    f2p_total = b_failed_n
    if v_code == 0 and regression_delta == 0:
        f2p_passed = b_failed_n
    else:
        f2p_passed = max(0, b_failed_n - r_failed_n)
    return (regression_delta, f2p_passed, f2p_total, p2p_passed, p2p_total)


class BenchmarkOrchestrator:
    """Executes the (Tool x Model x Task x Repeat) benchmark matrix against a target Git repository."""

    def __init__(
        self,
        repo_path: Path,
        tasks: list[TaskSpec],
        matrix: list[MatrixEntry],
        output_dir: Path,
        test_cmd: list[str] | None = None,
        lint_cmd: list[str] | None = None,
        timeout_seconds: int | str = 600,
        tasks_dir: Path | None = None,
        repeats: int = 1,
        concurrency: int = 1,
        pricing_overrides: dict[str, dict[str, float]] | None = None,
        run_baseline: bool = True,
        sandbox_isolation: str = "hooks",
        strict_tasks: bool = False,
        isolate_global_config: bool = False,
    ) -> None:
        if timeout_seconds == "auto":
            self.timeout_auto = True
            resolved_default_timeout = 600
        elif (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, int)
            or not (1 <= timeout_seconds <= 86400)
        ):
            raise ValueError("timeout_seconds must be an integer between 1 and 86400, or 'auto'.")
        else:
            self.timeout_auto = False
            resolved_default_timeout = timeout_seconds
        if isinstance(repeats, bool) or not isinstance(repeats, int) or not (1 <= repeats <= 100):
            raise ValueError("repeats must be an integer between 1 and 100.")
        if isinstance(concurrency, bool) or not isinstance(concurrency, int) or not (1 <= concurrency <= 64):
            raise ValueError("concurrency must be an integer between 1 and 64.")
        if sandbox_isolation not in SANDBOX_ISOLATION_MODES:
            raise ValueError(
                f"sandbox_isolation must be one of {SANDBOX_ISOLATION_MODES}; got {sandbox_isolation!r}."
            )

        seen_cids: set[str] = set()
        for entry in matrix:
            cid = entry.config_id
            if cid in seen_cids:
                raise ValueError(
                    f"Duplicate matrix config_id '{cid}'. Provide distinct 'id' fields for duplicate (tool, model) entries."
                )
            seen_cids.add(cid)

        if strict_tasks:
            needs_review = assess_suite_readiness(tasks)
            if needs_review:
                raise ValueError(format_readiness_warning(needs_review, tasks_dir))

        self.repo_path = repo_path.resolve()
        self.tasks = tasks
        self.matrix = matrix
        self.output_dir = output_dir.resolve()
        self.test_cmd = test_cmd or ["python3", "-m", "unittest", "discover", "tests", "-v"]
        self.lint_cmd = lint_cmd
        self.timeout_seconds = resolved_default_timeout
        self.tasks_dir = tasks_dir
        self.repeats = repeats
        self.concurrency = concurrency
        self.pricing_overrides = pricing_overrides
        self.run_baseline = run_baseline
        self.sandbox_isolation = sandbox_isolation
        self.strict_tasks = strict_tasks
        self.isolate_global_config = bool(isolate_global_config)

        self._baseline_cache: dict[str, dict[str, Any] | None] = {}
        self._baseline_locks: dict[str, threading.Lock] = {}
        self._baseline_meta_lock = threading.Lock()
        self._io_lock = threading.Lock()

    def _resolve_task_auto_timeout(self, task: TaskSpec) -> int:
        if not self.timeout_auto:
            return self.timeout_seconds
        if (
            task.recommended_timeout_seconds is not None
            and not isinstance(task.recommended_timeout_seconds, bool)
            and 1 <= task.recommended_timeout_seconds <= 86400
        ):
            return task.recommended_timeout_seconds
        return DIFFICULTY_TIMEOUT_SECONDS.get(task.difficulty, self.timeout_seconds)

    def _resolve_effective_timeout(self, task: TaskSpec, entry: MatrixEntry) -> int:
        if entry.timeout_seconds is not None:
            return entry.timeout_seconds
        return self._resolve_task_auto_timeout(task)

    def _run_command_with_timeout(
        self,
        worktree_path: Path,
        cmd: list[str],
        timeout_seconds: int | None = None,
    ) -> tuple[int, str, bool]:
        eff_timeout = timeout_seconds if timeout_seconds is not None else self.timeout_seconds
        return run_command_in_worktree(worktree_path, cmd, timeout_seconds=eff_timeout)

    def _run_command_in_worktree(self, worktree_path: Path, cmd: list[str]) -> tuple[int, str]:
        rc, out, _timed_out = self._run_command_with_timeout(worktree_path, cmd)
        return rc, out

    def _compute_run_content_hash(self, task: TaskSpec, entry: MatrixEntry) -> str:
        effective_test_cmd = task.test_cmd or self.test_cmd
        effective_timeout = self._resolve_effective_timeout(task, entry)
        test_patch_sha = ""
        if task.test_patch_path is not None and task.test_patch_path.is_file():
            test_patch_sha = hashlib.sha256(task.test_patch_path.read_bytes()).hexdigest()
        env_sha = hashlib.sha256(
            json.dumps(sorted(entry.env.items()), separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        pricing_4 = list(
            resolve_model_pricing(
                entry.model,
                pricing_override=entry.pricing,
                custom_pricing_catalog=self.pricing_overrides,
            )[:4]
        )
        cache_write_1h_rate = resolve_model_cache_write_1h_rate(
            entry.model,
            pricing_override=entry.pricing,
            custom_pricing_catalog=self.pricing_overrides,
        )
        payload = {
            "harness_schema": HARNESS_SCHEMA_VERSION,
            "sandbox_isolation": self.sandbox_isolation,
            "isolate_global_config": self.isolate_global_config,
            "base_commit": task.base_commit,
            "prompt": build_agent_prompt(task.prompt, effective_timeout),
            "test_patch_sha256": test_patch_sha,
            "test_cmd": list(effective_test_cmd),
            "lint_cmd": list(self.lint_cmd) if self.lint_cmd else [],
            "timeout_seconds": effective_timeout,
            "tool": entry.tool,
            "model": entry.model,
            "command_template": entry.command_template,
            "argv": list(entry.argv) if entry.argv is not None else None,
            "env_sha256": env_sha,
            "pricing": pricing_4,
            "cache_write_1h_rate": cache_write_1h_rate,
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]

    def _persist_run_artifacts(
        self,
        safe_run_id: str,
        *,
        raw_diff: str,
        verify_log: str,
        stdout: str,
        stderr: str,
        transcript_path: str | Path | None = None,
    ) -> str:
        runs_root = (self.output_dir / "runs").resolve()
        runs_root.mkdir(parents=True, exist_ok=True)
        art_dir = (runs_root / safe_run_id).resolve()
        art_dir.relative_to(runs_root)
        if art_dir == runs_root:
            raise ValueError(f"Unsafe artifact directory path: {safe_run_id!r}")
        art_dir.mkdir(parents=True, exist_ok=True)
        (art_dir / "agent.patch").write_text(raw_diff, encoding="utf-8")
        (art_dir / "verify.log").write_text(verify_log, encoding="utf-8")
        (art_dir / "stdout.log").write_text(stdout, encoding="utf-8")
        (art_dir / "stderr.log").write_text(stderr, encoding="utf-8")
        dst_tp = art_dir / "transcript.jsonl"
        wrote_transcript = False
        if transcript_path is not None:
            src_tp = Path(transcript_path)
            if src_tp.is_file() and not os.path.islink(src_tp):
                if os.path.islink(dst_tp):
                    dst_tp.unlink()
                if not dst_tp.exists() or src_tp.resolve() != dst_tp.resolve():
                    dst_tp.write_bytes(src_tp.read_bytes())
                wrote_transcript = True
        if not wrote_transcript and (dst_tp.exists() or os.path.islink(dst_tp)):
            dst_tp.unlink()
        return f"runs/{safe_run_id}"

    def _compute_baseline_for_task(self, task: TaskSpec) -> dict[str, Any] | None:
        effective_test_cmd = task.test_cmd or self.test_cmd
        try:
            with WorktreeSandbox(self.repo_path, task.base_commit, isolation="none") as sandbox:
                if not sandbox.apply_patch(task.test_patch_path):
                    return None
                b_code, b_out, b_timed_out = self._run_command_with_timeout(
                    sandbox.worktree_path,
                    effective_test_cmd,
                    timeout_seconds=self._resolve_task_auto_timeout(task),
                )
                if b_timed_out:
                    return None
                details = parse_test_runner_details(b_out, exit_code=b_code)
                details["env_error"] = detect_verification_env_error(b_out, b_code)
                return details
        except Exception:
            return None

    def _get_or_compute_baseline(self, task: TaskSpec) -> dict[str, Any] | None:
        with self._baseline_meta_lock:
            if task.task_id in self._baseline_cache:
                return self._baseline_cache[task.task_id]
            task_lock = self._baseline_locks.setdefault(task.task_id, threading.Lock())
        with task_lock:
            with self._baseline_meta_lock:
                if task.task_id in self._baseline_cache:
                    return self._baseline_cache[task.task_id]
            result = self._compute_baseline_for_task(task)
            if result is not None and result.get("env_error"):
                # Environment failure: never cache, so the next configuration retries the baseline
                return result
            with self._baseline_meta_lock:
                self._baseline_cache[task.task_id] = result
            return result

    def _write_live_status(
        self,
        records_by_slot: dict[tuple[str, str, int], BenchmarkRunRecord],
        active_runs: dict[tuple[str, str, int], dict[str, Any]],
        total_runs: int,
        recent_step_logs: list[str],
    ) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        status_path = self.output_dir / "LIVE_STATUS.md"

        current_slots = {
            (t.task_id, m.config_id, tr)
            for t in self.tasks
            for m in self.matrix
            for tr in range(1, self.repeats + 1)
        }
        done_count = sum(1 for k in current_slots if k in records_by_slot and k not in active_runs)
        pct = (done_count / total_runs * 100.0) if total_runs > 0 else 0.0
        filled = int(round((done_count / max(1, total_runs)) * 12))
        bar = "█" * filled + "░" * max(0, 12 - filled)
        now_str = datetime.now().strftime("%H:%M:%S")

        lines = [
            "# 📡 Live Benchmark Progress (`LIVE_STATUS.md`)",
            "",
            f"**Last Updated**: `{now_str}` | **Overall Progress**: `[{bar}] {done_count}/{total_runs} runs ({pct:.1f}%)` | **Concurrency**: `{self.concurrency}`",
            "",
        ]
        if active_runs:
            lines.append(f"## 🔄 Currently Running ({len(active_runs)} active)")
            for slot_key, info in sorted(active_runs.items()):
                lines.append(
                    f"- `[{info['idx']}/{total_runs}]` **{info['task_id']}** | `{info['config_id']}` (trial `{slot_key[2]}`) | "
                    f"elapsed=`{info['elapsed']:.1f}s` (timeout=`{info['timeout']}s`) | steps=`{info['steps']}`"
                )
            lines.append("")
        else:
            lines.extend(["## ✅ All Benchmark Runs Completed!", ""])

        lines.extend(
            [
                f"## 📊 {len(self.tasks)}-Task × {len(self.matrix)}-Config × {self.repeats}-Trial Status Board",
                "",
                "| # | Task ID | Config | Trial | Status | Elapsed / Latency | Steps / Turns | Diff (+ / -) | Cost |",
                "| :---: | :--- | :--- | :---: | :--- | :---: | :---: | :---: | :---: |",
            ]
        )

        row_num = 1
        for t in self.tasks:
            for m in self.matrix:
                for tr in range(1, self.repeats + 1):
                    key = (t.task_id, m.config_id, tr)
                    if key in active_runs:
                        info = active_runs[key]
                        st = f"🔄 **RUNNING** ({info['elapsed']:.0f}s)"
                        lat = f"{info['elapsed']:.1f}s..."
                        turns = f"{info['steps']} steps"
                        diff_s = "..."
                        cost_s = "..."
                    elif key in records_by_slot:
                        rec = records_by_slot[key]
                        st = (
                            "✅ **PASS**"
                            if rec.correctness.pass_at_1
                            else f"❌ **FAIL** (`{rec.correctness.failure_reason}`)"
                        )
                        lat = f"{rec.economics.wall_clock_seconds:.1f}s"
                        turns = f"{rec.efficiency.total_turns}"
                        diff_s = f"+{rec.hygiene.lines_added}/-{rec.hygiene.lines_deleted} ({rec.hygiene.diff_churn_score}x)"
                        cost_s = f"${rec.economics.estimated_cost_usd:.4f}"
                    else:
                        st = "⏳ PENDING"
                        lat = "-"
                        turns = "-"
                        diff_s = "-"
                        cost_s = "-"
                    lines.append(
                        f"| {row_num} | `{t.task_id}` | `{m.config_id}` | {tr} | {st} | {lat} | {turns} | {diff_s} | {cost_s} |"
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

        _atomic_write_text(status_path, "\n".join(lines))

    def evaluate_single_run(
        self,
        task: TaskSpec,
        entry: MatrixEntry,
        step_callback: object = None,
        trial_index: int = 1,
        content_hash: str = "",
        concurrent_mode: bool = False,
    ) -> BenchmarkRunRecord:
        adapter = create_adapter(entry)
        effective_timeout = self._resolve_effective_timeout(task, entry)
        agent_prompt = build_agent_prompt(task.prompt, effective_timeout)
        effective_hash = content_hash or self._compute_run_content_hash(task, entry)
        if self.repeats == 1 and trial_index == 1:
            run_id = f"{entry.config_id}-{task.task_id}".replace("/", "_")
        else:
            run_id = f"{entry.config_id}-{task.task_id}-t{trial_index}".replace("/", "_")
        safe_run_id = _make_safe_run_id(entry.config_id, task.task_id, trial_index)
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        exempt_paths: set[str] = set()
        for patch_path in (task.test_patch_path, task.ground_truth_patch_path):
            if patch_path is not None and patch_path.is_file():
                try:
                    exempt_paths.update(
                        _extract_patch_reset_targets(patch_path.read_text(encoding="utf-8", errors="ignore"))
                    )
                except OSError:
                    pass

        with WorktreeSandbox(
            self.repo_path,
            task.base_commit,
            isolation=self.sandbox_isolation,
            exempt_paths=exempt_paths,
            isolate_global_config=self.isolate_global_config,
        ) as sandbox:
            # 1. Execute agent in contamination-free isolated snapshot sandbox
            exec_res = adapter.execute(
                worktree_path=sandbox.worktree_path,
                prompt=agent_prompt,
                model=entry.model,
                timeout_seconds=effective_timeout,
                extra_env=sandbox.agent_env(entry.env, tool=entry.tool),
                step_callback=step_callback,
                concurrent_mode=concurrent_mode,
                isolate_global_config=self.isolate_global_config,
                sandbox_isolation=self.sandbox_isolation,
                mcp_config_path=getattr(sandbox, "empty_mcp_config_path", None),
            )
            # Kill anything the agent left running (background tasks, detached test runs) before measuring
            sandbox.reap_processes()

            v_out = ""
            v_timed_out = False
            f2p_passed = 0
            f2p_total = 0
            p2p_passed = 0
            p2p_total = 0
            test_framework = "generic"
            source_code_edits = 0

            if exec_res["tool_exit_code"] == 127:
                lines_added = 0
                lines_deleted = 0
                src_churn_lines = (0, 0)
                edited_files: list[str] = []
                raw_diff = ""
                linter_warnings = 0
                v_code = 127
                v_out = exec_res["stderr"] or "CLI executable not found."
                tests_passed = 0
                tests_failed = 0
                regression_delta = 0
                pass_at_1 = False
                failure_reason = "cli_missing"
            else:
                # 2. Measure Git diff churn BEFORE restoring isolated controls or applying test_patch.diff
                diff_stats = sandbox.capture_diff_stats()
                lines_added = diff_stats["lines_added"]
                lines_deleted = diff_stats["lines_deleted"]
                edited_files = diff_stats["edited_files"]
                raw_diff = diff_stats["raw_diff"]
                src_numstat = [
                    (f_add, f_del)
                    for path_s, f_add, f_del in diff_stats.get("file_numstat", [])
                    if not _is_test_path(path_s)
                ]
                src_churn_lines = (
                    sum(a for a, _ in src_numstat),
                    sum(d for _, d in src_numstat),
                )
                source_code_edits = sum(
                    f_add + f_del
                    for path_s, f_add, f_del in diff_stats.get("file_numstat", [])
                    if classify_changed_path(path_s) == "source_code"
                )
                # Restore neutralized repo hooks/rules so verification sees the authentic base tree
                sandbox.restore_isolated_controls(skip_paths=edited_files)

                # 3. Optional linter check
                linter_warnings = 0
                if self.lint_cmd:
                    l_code, l_out, _l_to = self._run_command_with_timeout(
                        sandbox.worktree_path, self.lint_cmd, timeout_seconds=effective_timeout
                    )
                    if l_code != 0:
                        linter_warnings = max(1, len([ln for ln in l_out.splitlines() if ln.strip()]))

                # 4. Apply hidden verification test patch (fail closed if patch cannot apply)
                patch_ok = sandbox.apply_patch(task.test_patch_path)

                # 5. Run verification test suite (always runs post-kill for diagnostics when patch_ok)
                if not patch_ok:
                    v_code = 1
                    v_out = sandbox.last_patch_error or "Failed to apply verification test patch."
                    tests_passed = 0
                    tests_failed = 1
                    regression_delta = 0
                    pass_at_1 = False
                    failure_reason = "patch_apply_failed"
                else:
                    baseline = self._get_or_compute_baseline(task) if self.run_baseline else None
                    effective_test_cmd = task.test_cmd or self.test_cmd
                    v_code, v_out, v_timed_out = self._run_command_with_timeout(
                        sandbox.worktree_path,
                        effective_test_cmd,
                        timeout_seconds=effective_timeout,
                    )
                    run_details = parse_test_runner_details(v_out, exit_code=v_code)
                    tests_passed = int(run_details["tests_passed"])
                    tests_failed = int(run_details["tests_failed"])
                    test_framework = str(run_details["framework"])
                    baseline_env_error = str(baseline.get("env_error") or "") if baseline else ""
                    env_error = detect_verification_env_error(v_out, v_code) or (
                        f"baseline: {baseline_env_error}" if baseline_env_error else ""
                    )
                    if env_error:
                        v_out = f"[verification_error] {env_error}\n{v_out}"
                    (
                        regression_delta,
                        f2p_passed,
                        f2p_total,
                        p2p_passed,
                        p2p_total,
                    ) = _compute_regression_and_f2p_p2p(
                        None if baseline_env_error else baseline, run_details, v_code
                    )

                    # Strict timeout = FAIL (post-kill verification above still records diagnostics)
                    pass_at_1 = (
                        patch_ok
                        and (not exec_res["timed_out"])
                        and (not v_timed_out)
                        and (not env_error)
                        and (v_code == 0)
                        and (regression_delta == 0)
                    )
                    if exec_res["timed_out"] or v_timed_out:
                        failure_reason = "timeout"
                    elif env_error:
                        failure_reason = "verification_error"
                    elif pass_at_1:
                        failure_reason = "passed"
                    elif exec_res["tool_exit_code"] != 0 and (lines_added + lines_deleted == 0):
                        failure_reason = "tool_error"
                    elif lines_added + lines_deleted == 0:
                        failure_reason = "no_edits"
                    else:
                        failure_reason = "test_failed"

            # Persist artifacts (including ephemeral brain/session transcript) BEFORE sandbox exit cleans _parent_tmp
            raw_transcript_path = exec_res.get("transcript_path")
            artifact_rel = self._persist_run_artifacts(
                safe_run_id,
                raw_diff=raw_diff,
                verify_log=v_out,
                stdout=exec_res["stdout"],
                stderr=exec_res["stderr"],
                transcript_path=raw_transcript_path,
            )
            persisted_transcript = self.output_dir / artifact_rel / "transcript.jsonl"
            effective_transcript = persisted_transcript if persisted_transcript.is_file() else raw_transcript_path

            # 6. Compute 4-layer telemetry (use .get() on new keys for _spy_parse mock compatibility)
            parsed_telemetry = parse_agent_telemetry(
                stdout=exec_res["stdout"],
                stderr=exec_res["stderr"],
                edited_files=edited_files,
                relevant_files=task.relevant_files,
                model=entry.model,
                prompt_text=agent_prompt,
                transcript_path=effective_transcript,
                worktree_path=sandbox.worktree_path,
                tool_exit_code=exec_res["tool_exit_code"],
                pricing_override=entry.pricing,
                custom_pricing_catalog=self.pricing_overrides,
                tool=entry.tool,
            )
            hook_denials = int(parsed_telemetry.get("hook_denials", 0))
            if (
                hook_denials > 0
                and source_code_edits == 0
                and failure_reason in ("tool_error", "no_edits", "test_failed")
            ):
                failure_reason = "hook_blocked"

            churn_score = calculate_diff_churn_score(
                lines_added=src_churn_lines[0],
                lines_deleted=src_churn_lines[1],
                ground_truth_lines_changed=task.ground_truth_lines_changed,
            )
            dep_hallucinations = detect_dependency_hallucinations(
                diff_text=raw_diff, stdout=exec_res["stdout"]
            )

            prompt_tok = int(parsed_telemetry["prompt_tokens"])
            return BenchmarkRunRecord(
                benchmark_run_id=run_id,
                timestamp=timestamp,
                meta=RunMeta(
                    repo_path=str(self.repo_path),
                    base_commit=task.base_commit,
                    task=task.task_id,
                    tool=entry.tool,
                    model=entry.model,
                    config_id=entry.config_id,
                    label=entry.display_label,
                    canonical_model=entry.effective_canonical_model,
                    trial_index=trial_index,
                    content_hash=effective_hash,
                    artifact_dir=artifact_rel,
                    isolate_global_config=self.isolate_global_config,
                ),
                correctness=CorrectnessMetrics(
                    pass_at_1=pass_at_1,
                    tests_passed=tests_passed,
                    tests_failed=tests_failed,
                    regression_delta=regression_delta,
                    verification_exit_code=v_code,
                    failure_reason=failure_reason,
                    fail_to_pass_passed=f2p_passed,
                    fail_to_pass_total=f2p_total,
                    pass_to_pass_passed=p2p_passed,
                    pass_to_pass_total=p2p_total,
                    test_framework=test_framework,
                ),
                efficiency=EfficiencyMetrics(
                    total_turns=parsed_telemetry["total_turns"],
                    patch_application_failures=parsed_telemetry["patch_application_failures"],
                    files_inspected=parsed_telemetry["files_inspected"],
                    files_edited=parsed_telemetry["files_edited"],
                    file_relevance_precision=parsed_telemetry["file_relevance_precision"],
                    error_self_correction_ratio=parsed_telemetry["error_self_correction_ratio"],
                    hook_denials=hook_denials,
                    tool_calls_read=int(parsed_telemetry.get("tool_calls_read", 0)),
                    tool_calls_edit=int(parsed_telemetry.get("tool_calls_edit", 0)),
                    tool_calls_bash=int(parsed_telemetry.get("tool_calls_bash", 0)),
                    tool_calls_other=int(parsed_telemetry.get("tool_calls_other", 0)),
                ),
                economics=EconomicsMetrics(
                    prompt_tokens=prompt_tok,
                    completion_tokens=parsed_telemetry["completion_tokens"],
                    token_in_out_ratio=parsed_telemetry["token_in_out_ratio"],
                    wall_clock_seconds=exec_res["wall_clock_seconds"],
                    timed_out=exec_res["timed_out"],
                    estimated_cost_usd=parsed_telemetry["estimated_cost_usd"],
                    uncached_input_tokens=int(parsed_telemetry.get("uncached_input_tokens", prompt_tok)),
                    cache_read_tokens=int(parsed_telemetry.get("cache_read_tokens", 0)),
                    cache_creation_tokens=int(parsed_telemetry.get("cache_creation_tokens", 0)),
                    cache_hit_rate=float(parsed_telemetry.get("cache_hit_rate", 0.0)),
                    telemetry_source=str(parsed_telemetry.get("telemetry_source", "unknown")),
                    cost_source=str(parsed_telemetry.get("cost_source", "estimated")),
                    thinking_tokens=int(parsed_telemetry.get("thinking_tokens", 0)),
                    cache_creation_1h_tokens=int(parsed_telemetry.get("cache_creation_1h_tokens", 0)),
                    turn1_prompt_tokens=int(parsed_telemetry.get("turn1_prompt_tokens", 0)),
                    peak_prompt_tokens=int(parsed_telemetry.get("peak_prompt_tokens", 0)),
                    cache_write_unmeasured=bool(parsed_telemetry.get("cache_write_unmeasured", False)),
                    estimated_cache_write_tokens=int(parsed_telemetry.get("estimated_cache_write_tokens", 0)),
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

    def _ordered_records(
        self,
        records_by_slot: dict[tuple[str, str, int], BenchmarkRunRecord],
        current_slot_order: list[tuple[str, str, int]],
        preexisting_slot_order: list[tuple[str, str, int]],
    ) -> list[BenchmarkRunRecord]:
        ordered: list[BenchmarkRunRecord] = []
        seen: set[tuple[str, str, int]] = set()
        for slot in current_slot_order:
            if slot in records_by_slot:
                ordered.append(records_by_slot[slot])
                seen.add(slot)
        for slot in preexisting_slot_order:
            if slot not in seen and slot in records_by_slot:
                ordered.append(records_by_slot[slot])
                seen.add(slot)
        return ordered

    def run_all(self) -> list[BenchmarkRunRecord]:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        live_log_path = self.output_dir / "live.log"
        jsonl_path = self.output_dir / "results.jsonl"

        existing_records: list[BenchmarkRunRecord] = (
            load_records_from_jsonl(jsonl_path) if jsonl_path.exists() else []
        )
        records_by_slot: dict[tuple[str, str, int], BenchmarkRunRecord] = {}
        preexisting_slot_order: list[tuple[str, str, int]] = []
        for rec in existing_records:
            slot = (rec.meta.task, rec.meta.config_id, rec.meta.trial_index)
            if slot not in records_by_slot:
                preexisting_slot_order.append(slot)
            records_by_slot[slot] = rec

        jobs: list[tuple[int, TaskSpec, MatrixEntry, int, str]] = []
        current_slot_order: list[tuple[str, str, int]] = []
        job_idx = 1
        for task in self.tasks:
            for entry in self.matrix:
                chash = self._compute_run_content_hash(task, entry)
                for trial in range(1, self.repeats + 1):
                    jobs.append((job_idx, task, entry, trial, chash))
                    current_slot_order.append((task.task_id, entry.config_id, trial))
                    job_idx += 1

        total_runs = len(jobs)
        task_catalog = load_task_catalog(self.tasks_dir)
        recent_step_logs: list[str] = []
        active_runs: dict[tuple[str, str, int], dict[str, Any]] = {}
        pending_jobs: list[tuple[int, TaskSpec, MatrixEntry, int, str]] = []

        for idx, task, entry, trial, chash in jobs:
            slot = (task.task_id, entry.config_id, trial)
            existing = records_by_slot.get(slot)
            if (
                existing is not None
                and existing.meta.content_hash != ""
                and existing.meta.content_hash == chash
                and existing.correctness.failure_reason not in _NON_CACHEABLE_FAILURES
            ):
                skip_msg = (
                    f"[{idx}/{total_runs}] Completed (cached): task={task.task_id} | "
                    f"config={entry.config_id} | trial={trial}"
                )
                print(skip_msg, flush=True)
                recent_step_logs.append(skip_msg)
            else:
                pending_jobs.append((idx, task, entry, trial, chash))

        concurrent_mode = self.concurrency > 1

        def _execute_job(job: tuple[int, TaskSpec, MatrixEntry, int, str]) -> BenchmarkRunRecord:
            idx, task, entry, trial, chash = job
            slot = (task.task_id, entry.config_id, trial)
            eff_timeout = self._resolve_effective_timeout(task, entry)
            trial_suffix = f" | trial={trial}/{self.repeats}" if self.repeats > 1 else ""
            start_banner = (
                f"[{idx}/{total_runs}] Starting: task={task.task_id} | tool={entry.tool} | "
                f"model={entry.model}{trial_suffix} ..."
            )
            with self._io_lock:
                print(start_banner, flush=True)
                recent_step_logs.append(start_banner)
                with live_log_path.open("a", encoding="utf-8") as lf:
                    lf.write(start_banner + "\n")
                active_runs[slot] = {
                    "idx": idx,
                    "task_id": task.task_id,
                    "config_id": entry.config_id,
                    "elapsed": 0.0,
                    "timeout": eff_timeout,
                    "steps": 0,
                }
                self._write_live_status(
                    records_by_slot=records_by_slot,
                    active_runs=active_runs,
                    total_runs=total_runs,
                    recent_step_logs=recent_step_logs,
                )

            def _on_step(formatted_line: str | None, elapsed: float, active_steps: int) -> None:
                with self._io_lock:
                    if formatted_line:
                        prefixed = (
                            f"[{entry.config_id} {task.task_id} t{trial}] {formatted_line.lstrip()}"
                            if concurrent_mode
                            else formatted_line
                        )
                        if concurrent_mode:
                            print(prefixed, flush=True)
                        recent_step_logs.append(prefixed)
                        with live_log_path.open("a", encoding="utf-8") as lf:
                            lf.write(prefixed + "\n")
                    if slot in active_runs:
                        active_runs[slot]["elapsed"] = elapsed
                        active_runs[slot]["steps"] = active_steps
                    self._write_live_status(
                        records_by_slot=records_by_slot,
                        active_runs=active_runs,
                        total_runs=total_runs,
                        recent_step_logs=recent_step_logs,
                    )

            rec = self.evaluate_single_run(
                task=task,
                entry=entry,
                step_callback=_on_step,
                trial_index=trial,
                content_hash=chash,
                concurrent_mode=concurrent_mode,
            )

            outcome = "PASS" if rec.correctness.pass_at_1 else f"FAIL ({rec.correctness.failure_reason})"
            finish_banner = (
                f"[{idx}/{total_runs}] Finished: {outcome} | task={task.task_id} | config={entry.config_id}{trial_suffix} | "
                f"time={rec.economics.wall_clock_seconds}s | turns={rec.efficiency.total_turns} | "
                f"tokens={rec.economics.prompt_tokens}/{rec.economics.completion_tokens} "
                f"(cache={round(rec.economics.cache_hit_rate * 100.0, 1):.1f}%) | "
                f"diff=+{rec.hygiene.lines_added}/-{rec.hygiene.lines_deleted} ({rec.hygiene.diff_churn_score}x) | "
                f"cost=${rec.economics.estimated_cost_usd:.4f}"
            )
            with self._io_lock:
                records_by_slot[slot] = rec
                active_runs.pop(slot, None)
                print(finish_banner, flush=True)
                recent_step_logs.append(finish_banner)
                with live_log_path.open("a", encoding="utf-8") as lf:
                    lf.write(finish_banner + "\n\n")
                ordered = self._ordered_records(records_by_slot, current_slot_order, preexisting_slot_order)
                generate_reports(
                    records=ordered,
                    output_dir=self.output_dir,
                    task_catalog=task_catalog,
                )
                self._write_live_status(
                    records_by_slot=records_by_slot,
                    active_runs=active_runs,
                    total_runs=total_runs,
                    recent_step_logs=recent_step_logs,
                )
            return rec

        if pending_jobs:
            if self.sandbox_isolation != "none":
                print(
                    f"[Sandbox] Isolation mode: {self.sandbox_isolation} "
                    "(neutralized repo controls are restored before verification)",
                    flush=True,
                )
            if not self.isolate_global_config:
                active_user_hooks = detect_active_user_hooks()
                if active_user_hooks:
                    print(
                        f"[Warning] Active user-global hooks detected ({', '.join(active_user_hooks)}); "
                        "these run outside the repo sandbox and may affect agent behavior.",
                        flush=True,
                    )
            if concurrent_mode:
                with ThreadPoolExecutor(max_workers=self.concurrency) as pool:
                    futures = [pool.submit(_execute_job, job) for job in pending_jobs]
                    for fut in as_completed(futures):
                        fut.result()
            else:
                for job in pending_jobs:
                    _execute_job(job)

        final_records = self._ordered_records(records_by_slot, current_slot_order, preexisting_slot_order)
        if final_records and not pending_jobs:
            with self._io_lock:
                generate_reports(
                    records=final_records,
                    output_dir=self.output_dir,
                    task_catalog=task_catalog,
                )
                self._write_live_status(
                    records_by_slot=records_by_slot,
                    active_runs={},
                    total_runs=total_runs,
                    recent_step_logs=recent_step_logs,
                )
        return final_records
