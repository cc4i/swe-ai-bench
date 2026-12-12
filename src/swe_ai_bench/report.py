"""Multi-format Benchmark Report Generator (results.jsonl, report.md, report.html)."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import replace
import html
import json
import math
import os
from pathlib import Path
import re
import threading
from typing import Any

from swe_ai_bench.models import BenchmarkRunRecord, normalize_canonical_model
from swe_ai_bench.telemetry import (
    is_telemetry_measured,
    parse_agent_telemetry,
    reprice_telemetry_totals,
)

DEFAULT_TASK_CATALOG: dict[str, dict[str, str]] = {}

_META_STRING_KEYS = frozenset(
    {"short_id", "title", "difficulty", "summary", "criteria", "files", "category", "language"}
)

_EXT_TO_LANGUAGE: dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".rb": "ruby",
    ".c": "c_cpp",
    ".cc": "c_cpp",
    ".cpp": "c_cpp",
    ".cxx": "c_cpp",
    ".h": "c_cpp",
    ".hpp": "c_cpp",
}

_WILSON_Z_95 = 1.959963984540054

_FAILURE_REASON_ORDER: tuple[str, ...] = (
    "passed",
    "test_failed",
    "timeout",
    "no_edits",
    "hook_blocked",
    "tool_error",
    "patch_apply_failed",
    "cli_missing",
    "verification_error",
)

_FAILURE_REASON_COLORS: dict[str, str] = {
    "passed": "#22c55e",
    "test_failed": "#ef4444",
    "timeout": "#f59e0b",
    "no_edits": "#64748b",
    "hook_blocked": "#f97316",
    "tool_error": "#ec4899",
    "patch_apply_failed": "#a855f7",
    "cli_missing": "#94a3b8",
    "verification_error": "#eab308",
}

_FAILURE_REASON_FALLBACK_COLOR: str = "#475569"

_FALLBACK_PALETTE: list[str] = [
    "#38bdf8",
    "#a855f7",
    "#22c55e",
    "#f59e0b",
    "#ec4899",
    "#14b8a6",
]


def _percentile_r7(values: list[float], q: float) -> float:
    """Compute R-7 linear-interpolated percentile q in [0, 100], matching statistics.median at q=50."""
    if not values:
        return 0.0
    s = sorted(float(v) for v in values)
    if len(s) == 1:
        return round(s[0], 2)
    pos = (max(0.0, min(100.0, float(q))) / 100.0) * (len(s) - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return round(s[lo], 2)
    return round(s[lo] + (s[hi] - s[lo]) * (pos - lo), 2)


def _format_compact_tokens(count: int) -> str:
    n = int(count)
    sign = "-" if n < 0 else ""
    a = abs(n)
    if a >= 999_500:
        return f"{sign}{a / 1_000_000:.2f}M"
    if a >= 99_950:
        return f"{sign}{a / 1_000:.0f}k"
    if a >= 1_000:
        return f"{sign}{a / 1_000:.1f}k"
    return f"{sign}{a}"


def _ordered_failure_items(
    failure_counts: dict[str, int],
    *,
    include_passed: bool = True,
) -> list[tuple[str, int]]:
    order_index = {name: idx for idx, name in enumerate(_FAILURE_REASON_ORDER)}
    fallback_idx = len(_FAILURE_REASON_ORDER)
    filtered = [
        (state, int(cnt))
        for state, cnt in failure_counts.items()
        if int(cnt) > 0 and (include_passed or state != "passed")
    ]
    filtered.sort(key=lambda kv: (order_index.get(kv[0], fallback_idx), kv[0]))
    return filtered


def _format_compact_failure_summary(failure_counts: dict[str, int]) -> str:
    if not failure_counts:
        return "-"
    total_positive = sum(int(v) for v in failure_counts.values() if int(v) > 0)
    if total_positive <= 0:
        return "-"
    non_passed = _ordered_failure_items(failure_counts, include_passed=False)
    if non_passed:
        return ", ".join(f"{k}:{v}" for k, v in non_passed)
    passed_n = int(failure_counts.get("passed", 0))
    return f"all passed ({passed_n}/{passed_n})"


def _sorted_summaries_by_angle1(summaries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        summaries,
        key=lambda s: (
            -s.get("composite_score", 0.0),
            -s["pass_rate_pct"],
            s["avg_latency_sec"],
            s["config_id"],
        ),
    )


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        tmp_path.write_text(text, encoding="utf-8")
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _infer_language_from_files(files_str: str) -> str:
    cleaned = re.sub(r"\s*\(\+more\)\s*$", "", (files_str or "").strip(), flags=re.IGNORECASE)
    if not cleaned:
        return "unknown"
    counts: Counter[str] = Counter()
    for token in re.split(r"[,|]", cleaned):
        part = token.strip().strip("`")
        if not part:
            continue
        ext = Path(part).suffix.lower()
        lang = _EXT_TO_LANGUAGE.get(ext)
        if lang:
            counts[lang] += 1
    if not counts:
        return "unknown"
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]


def _default_task_meta(task_id: str) -> dict[str, str]:
    short_id = "-".join(task_id.split("-")[:2]) if "-" in task_id else task_id
    return {
        "short_id": short_id,
        "title": task_id.replace("-", " ").title(),
        "difficulty": "Standard",
        "summary": f"Benchmark evaluation task {task_id} verifying functional correctness and diff hygiene.",
        "criteria": "Pass all hidden evaluation tests (exit code 0, 0 regressions).",
        "files": "Target repository source files",
        "category": "other",
        "language": "unknown",
    }


def load_task_catalog(tasks_dir: Path | None) -> dict[str, dict[str, str]]:
    """Load optional per-task meta.json overrides from tasks_dir/<task_id>/meta.json."""
    if tasks_dir is None or not tasks_dir.exists() or not tasks_dir.is_dir():
        return {}
    catalog: dict[str, dict[str, str]] = {}
    for entry in sorted(tasks_dir.iterdir()):
        if not entry.is_dir():
            continue
        meta_path = entry / "meta.json"
        if not meta_path.is_file():
            continue
        try:
            raw = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(raw, dict):
            continue
        merged = _default_task_meta(entry.name)
        explicit_lang = False
        for key in _META_STRING_KEYS:
            val = raw.get(key)
            if isinstance(val, str) and val.strip():
                merged[key] = val.strip()
                if key == "language":
                    explicit_lang = True
        if not explicit_lang:
            merged["language"] = _infer_language_from_files(merged["files"])
        catalog[entry.name] = merged
    return catalog


def _get_task_meta(
    task_id: str,
    task_catalog: dict[str, dict[str, str]] | None = None,
) -> dict[str, str]:
    merged = _default_task_meta(task_id)
    src: dict[str, str] | None = None
    if task_catalog and task_id in task_catalog:
        src = task_catalog[task_id]
    elif task_id in DEFAULT_TASK_CATALOG:
        src = DEFAULT_TASK_CATALOG[task_id]
    if src is not None:
        for key in _META_STRING_KEYS:
            val = src.get(key)
            if isinstance(val, str) and val.strip():
                merged[key] = val.strip()
        if not src.get("language"):
            merged["language"] = _infer_language_from_files(merged["files"])
    return merged


def _wilson_ci95_pct(successes: int, total: int) -> tuple[float, float]:
    if total <= 0:
        return (0.0, 0.0)
    z = _WILSON_Z_95
    z2 = z * z
    p = successes / float(total)
    denom = 1.0 + z2 / float(total)
    center = (p + z2 / (2.0 * float(total))) / denom
    half = (z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * float(total))) / float(total))) / denom
    lo = round(max(0.0, (center - half) * 100.0), 1)
    hi = round(min(100.0, (center + half) * 100.0), 1)
    return (lo, hi)


def compute_pareto_frontier(summaries: list[dict[str, Any]]) -> set[str]:
    """Return config_ids on the non-dominated (Pass@1 %, CPRT USD) Pareto frontier."""
    eligible = [
        s
        for s in summaries
        if s.get("resolved", 0) > 0
        and s.get("cprt_usd") is not None
        and s.get("cprt_eligible", True)
    ]
    frontier: set[str] = set()
    for cand in eligible:
        c_pass = float(cand["pass_rate_pct"])
        c_cprt = float(cand["cprt_usd"])
        dominated = False
        for other in eligible:
            if other["config_id"] == cand["config_id"]:
                continue
            o_pass = float(other["pass_rate_pct"])
            o_cprt = float(other["cprt_usd"])
            if o_pass >= c_pass and o_cprt <= c_cprt and (o_pass > c_pass or o_cprt < c_cprt):
                dominated = True
                break
        if not dominated:
            frontier.add(str(cand["config_id"]))
    return frontier


def _aggregate_groups(records: list[BenchmarkRunRecord]) -> list[dict[str, Any]]:
    grouped: dict[str, list[BenchmarkRunRecord]] = defaultdict(list)
    for rec in records:
        cid = rec.meta.config_id or f"{rec.meta.tool}:{rec.meta.model}"
        grouped[cid].append(rec)

    summaries: list[dict[str, Any]] = []
    for config_id, runs in sorted(grouped.items()):
        first = runs[0]
        tool = first.meta.tool
        model = first.meta.model
        label = first.meta.label or f"{tool} / {model}"
        canonical_model = first.meta.canonical_model or normalize_canonical_model(model)

        total = len(runs)
        resolved_runs = [r for r in runs if r.correctness.pass_at_1]
        resolved = len(resolved_runs)
        pass_rate = round((resolved / float(total)) * 100.0, 1) if total else 0.0
        ci_low, ci_high = _wilson_ci95_pct(resolved, total)

        by_task: dict[str, list[BenchmarkRunRecord]] = defaultdict(list)
        for r in runs:
            by_task[r.meta.task].append(r)
        repeats_observed = max((len(t_runs) for t_runs in by_task.values()), default=1)
        task_count = len(by_task)
        pass_at_k_pct = (
            round(
                (sum(1 for t_runs in by_task.values() if any(r.correctness.pass_at_1 for r in t_runs)) / float(task_count))
                * 100.0,
                1,
            )
            if task_count
            else 0.0
        )
        pass_pow_k_pct = (
            round(
                (sum(1 for t_runs in by_task.values() if t_runs and all(r.correctness.pass_at_1 for r in t_runs)) / float(task_count))
                * 100.0,
                1,
            )
            if task_count
            else 0.0
        )

        total_cost = sum(r.economics.estimated_cost_usd for r in runs)
        avg_cost = round(total_cost / float(total), 4) if total else 0.0
        cprt = round(total_cost / float(resolved), 4) if resolved > 0 else None
        latencies = [float(r.economics.wall_clock_seconds) for r in runs]
        avg_latency = round(sum(latencies) / float(total), 2) if total else 0.0
        p50_latency_sec = _percentile_r7(latencies, 50.0)
        p95_latency_sec = _percentile_r7(latencies, 95.0)
        min_latency_sec = round(min(latencies), 2) if latencies else 0.0
        max_latency_sec = round(max(latencies), 2) if latencies else 0.0
        avg_turns = round(sum(r.efficiency.total_turns for r in runs) / float(total), 1)
        avg_precision = round(
            sum(r.efficiency.file_relevance_precision for r in runs) / float(total), 2
        )
        avg_files_inspected = (
            round(sum(r.efficiency.files_inspected for r in runs) / float(total), 1) if total else 0.0
        )
        avg_files_edited = (
            round(sum(r.efficiency.files_edited for r in runs) / float(total), 1) if total else 0.0
        )
        total_patch_failures = sum(r.efficiency.patch_application_failures for r in runs)
        avg_self_correction = (
            round(sum(r.efficiency.error_self_correction_ratio for r in runs) / float(total), 2)
            if total
            else 0.0
        )
        total_hook_denials = sum(r.efficiency.hook_denials for r in runs)

        avg_churn = round(sum(r.hygiene.diff_churn_score for r in runs) / float(total), 2)
        avg_lines_added = (
            round(sum(r.hygiene.lines_added for r in runs) / float(total), 1) if total else 0.0
        )
        avg_lines_deleted = (
            round(sum(r.hygiene.lines_deleted for r in runs) / float(total), 1) if total else 0.0
        )
        f2p_passed_total = sum(r.correctness.fail_to_pass_passed for r in runs)
        f2p_total = sum(r.correctness.fail_to_pass_total for r in runs)
        f2p_pass_rate_pct = (
            round((f2p_passed_total / float(f2p_total)) * 100.0, 1) if f2p_total > 0 else None
        )
        total_regressions = sum(r.correctness.regression_delta for r in runs)
        regression_runs = sum(1 for r in runs if r.correctness.regression_delta > 0)
        regression_rate_pct = (
            round((regression_runs / float(total)) * 100.0, 1) if total > 0 else 0.0
        )
        total_lint_warnings = sum(r.hygiene.new_linter_warnings for r in runs)
        lint_clean_runs = sum(1 for r in runs if r.hygiene.new_linter_warnings == 0)
        lint_clean_rate_pct = (
            round((lint_clean_runs / float(total)) * 100.0, 1) if total > 0 else 0.0
        )
        total_dep_hallucinations = sum(r.hygiene.dependency_hallucination_count for r in runs)
        timed_out_runs = sum(1 for r in runs if r.economics.timed_out)
        timeout_rate_pct = round((timed_out_runs / float(total)) * 100.0, 1) if total > 0 else 0.0
        verified_patch_on_timeout_runs = sum(
            1
            for r in runs
            if (
                not r.correctness.pass_at_1
                and r.correctness.failure_reason == "timeout"
                and r.correctness.verification_exit_code == 0
                and r.correctness.regression_delta == 0
                and r.correctness.tests_failed == 0
                and r.correctness.tests_passed > 0
            )
        )

        total_prompt_sum = sum(r.economics.prompt_tokens for r in runs)
        total_completion_sum = sum(r.economics.completion_tokens for r in runs)
        total_tokens_all_runs = total_prompt_sum + total_completion_sum
        effective_tokens_per_pass = (
            int(round(total_tokens_all_runs / float(resolved))) if resolved > 0 else None
        )
        avg_prompt_tokens = int(round(total_prompt_sum / float(total))) if total else 0
        avg_completion_tokens = int(round(total_completion_sum / float(total))) if total else 0
        avg_total_tokens = avg_prompt_tokens + avg_completion_tokens
        avg_thinking_tokens = (
            int(round(sum(r.economics.thinking_tokens for r in runs) / float(total))) if total else 0
        )
        avg_turn1_prompt_tokens = (
            int(round(sum(r.economics.turn1_prompt_tokens for r in runs) / float(total)))
            if total
            else 0
        )
        avg_peak_prompt_tokens = (
            int(round(sum(r.economics.peak_prompt_tokens for r in runs) / float(total)))
            if total
            else 0
        )
        has_context_metrics = any(
            r.economics.turn1_prompt_tokens > 0 or r.economics.peak_prompt_tokens > 0 for r in runs
        )
        has_tool_mix_metrics = any(
            (
                r.efficiency.tool_calls_read
                + r.efficiency.tool_calls_edit
                + r.efficiency.tool_calls_bash
                + r.efficiency.tool_calls_other
            )
            > 0
            for r in runs
        )
        avg_tool_reads = (
            round(sum(r.efficiency.tool_calls_read for r in runs) / float(total), 1) if total else 0.0
        )
        avg_tool_edits = (
            round(sum(r.efficiency.tool_calls_edit for r in runs) / float(total), 1) if total else 0.0
        )
        avg_tool_bash = (
            round(sum(r.efficiency.tool_calls_bash for r in runs) / float(total), 1) if total else 0.0
        )
        cache_write_unmeasured_runs = sum(1 for r in runs if r.economics.cache_write_unmeasured)
        total_estimated_cache_write_tokens = sum(
            r.economics.estimated_cache_write_tokens for r in runs
        )
        avg_uncached_input_tokens = (
            int(round(sum(r.economics.uncached_input_tokens for r in runs) / float(total)))
            if total
            else 0
        )
        token_in_out_ratio = (
            round(total_prompt_sum / float(total_completion_sum), 1)
            if total_completion_sum > 0
            else None
        )
        telemetry_sources = sorted(
            {(r.economics.telemetry_source or "unknown").strip() or "unknown" for r in runs}
        )
        cost_sources = sorted(
            {(r.economics.cost_source or "estimated").strip() or "estimated" for r in runs}
        )

        total_cache_read_sum = sum(r.economics.cache_read_tokens for r in runs)
        avg_cache_read_tokens = int(round(total_cache_read_sum / float(total))) if total else 0
        avg_cache_hit_pct = (
            round((total_cache_read_sum / float(total_prompt_sum)) * 100.0, 1)
            if total_prompt_sum > 0
            else 0.0
        )

        failure_counts = dict(sorted(Counter(r.correctness.failure_reason for r in runs).items()))

        tok_eligible = (resolved > 0) and all(
            is_telemetry_measured(r.economics.telemetry_source) for r in resolved_runs
        )
        cprt_eligible = (resolved > 0) and all(
            is_telemetry_measured(r.economics.telemetry_source) for r in runs
        )

        if resolved > 0:
            res_avg_lat = round(
                sum(r.economics.wall_clock_seconds for r in resolved_runs) / float(resolved), 2
            )
            res_avg_prec = round(
                sum(r.efficiency.file_relevance_precision for r in resolved_runs) / float(resolved), 2
            )
            res_avg_tok = int(
                round(
                    sum(r.economics.prompt_tokens + r.economics.completion_tokens for r in resolved_runs)
                    / float(resolved)
                )
            )
            res_avg_churn = round(
                sum(r.hygiene.diff_churn_score for r in resolved_runs) / float(resolved), 2
            )
        else:
            res_avg_lat = 0.0
            res_avg_prec = 0.0
            res_avg_tok = 0
            res_avg_churn = 0.0

        summaries.append(
            {
                "config_id": config_id,
                "label": label,
                "canonical_model": canonical_model,
                "tool": tool,
                "model": model,
                "runs": total,
                "resolved": resolved,
                "has_resolved_scores": resolved > 0,
                "pass_rate_pct": pass_rate,
                "pass_ci95_low_pct": ci_low,
                "pass_ci95_high_pct": ci_high,
                "repeats_observed": repeats_observed,
                "pass_at_k_pct": pass_at_k_pct,
                "pass_pow_k_pct": pass_pow_k_pct,
                "avg_latency_sec": avg_latency,
                "timed_out_runs": timed_out_runs,
                "avg_turns": avg_turns,
                "avg_precision": avg_precision,
                "avg_cost_usd": avg_cost,
                "cprt_usd": cprt,
                "avg_churn": avg_churn,
                "total_regressions": total_regressions,
                "total_lint_warnings": total_lint_warnings,
                "avg_prompt_tokens": avg_prompt_tokens,
                "avg_completion_tokens": avg_completion_tokens,
                "avg_total_tokens": avg_total_tokens,
                "avg_cache_read_tokens": avg_cache_read_tokens,
                "avg_cache_hit_pct": avg_cache_hit_pct,
                "failure_counts": failure_counts,
                "tok_eligible": tok_eligible,
                "cprt_eligible": cprt_eligible,
                "resolved_avg_latency_sec": res_avg_lat,
                "resolved_avg_precision": res_avg_prec,
                "resolved_avg_total_tokens": res_avg_tok,
                "resolved_avg_churn": res_avg_churn,
                # Additive Four-Pillar & Latency-Percentile metrics (existing schema)
                "f2p_passed_total": f2p_passed_total,
                "f2p_total": f2p_total,
                "f2p_pass_rate_pct": f2p_pass_rate_pct,
                "regression_runs": regression_runs,
                "regression_rate_pct": regression_rate_pct,
                "avg_lines_added": avg_lines_added,
                "avg_lines_deleted": avg_lines_deleted,
                "lint_clean_runs": lint_clean_runs,
                "lint_clean_rate_pct": lint_clean_rate_pct,
                "total_dep_hallucinations": total_dep_hallucinations,
                "total_cost_usd": round(total_cost, 4),
                "total_tokens_all_runs": total_tokens_all_runs,
                "effective_tokens_per_pass": effective_tokens_per_pass,
                "avg_uncached_input_tokens": avg_uncached_input_tokens,
                "token_in_out_ratio": token_in_out_ratio,
                "telemetry_sources": telemetry_sources,
                "cost_sources": cost_sources,
                "avg_files_inspected": avg_files_inspected,
                "avg_files_edited": avg_files_edited,
                "total_patch_failures": total_patch_failures,
                "avg_self_correction": avg_self_correction,
                "total_hook_denials": total_hook_denials,
                "p50_latency_sec": p50_latency_sec,
                "p95_latency_sec": p95_latency_sec,
                "min_latency_sec": min_latency_sec,
                "max_latency_sec": max_latency_sec,
                "timeout_rate_pct": timeout_rate_pct,
                # Additive v1.6.0 diagnostics
                "verified_patch_on_timeout_runs": verified_patch_on_timeout_runs,
                "avg_thinking_tokens": avg_thinking_tokens,
                "avg_turn1_prompt_tokens": avg_turn1_prompt_tokens,
                "avg_peak_prompt_tokens": avg_peak_prompt_tokens,
                "has_context_metrics": has_context_metrics,
                "has_tool_mix_metrics": has_tool_mix_metrics,
                "avg_tool_reads": avg_tool_reads,
                "avg_tool_edits": avg_tool_edits,
                "avg_tool_bash": avg_tool_bash,
                "cache_write_unmeasured_runs": cache_write_unmeasured_runs,
                "total_estimated_cache_write_tokens": total_estimated_cache_write_tokens,
            }
        )

    # Compute TWO distinct Overall Score Angles (0..100) strictly over resolved cohorts:
    # Angle 1 (Engineering & Speed Focus — Interactive Pair-Programming):
    #   45% Pass@1 + 20% Speed + 15% File Precision + 10% Token Efficiency + 10% Diff Surgicality
    # Angle 2 (Pure Accuracy + Code Quality — Autonomous / Background PR Focus, Zero Speed/Token Penalty):
    #   65% Pass@1 + 25% Diff Surgicality (Symmetric 1.0x Churn) + 10% Zero-Regression & Lint Cleanliness
    if summaries:
        resolved_summaries = [s for s in summaries if s["resolved"] > 0]
        tok_eligible_summaries = [s for s in resolved_summaries if s["tok_eligible"]]

        min_lat = (
            min(max(0.01, s["resolved_avg_latency_sec"]) for s in resolved_summaries)
            if resolved_summaries
            else None
        )
        max_prec = (
            max(max(0.01, s["resolved_avg_precision"]) for s in resolved_summaries)
            if resolved_summaries
            else None
        )
        min_tok = (
            min(max(1, s["resolved_avg_total_tokens"]) for s in tok_eligible_summaries)
            if tok_eligible_summaries
            else None
        )

        for s in summaries:
            if s["resolved"] <= 0:
                s["speed_score"] = 0.0
                s["prec_score"] = 0.0
                s["tok_score"] = 0.0
                s["churn_score"] = 0.0
                s["hygiene_clean_score"] = 0.0
                s["composite_score"] = 0.0
                s["quality_score"] = 0.0
                continue

            pass_score = s["pass_rate_pct"]
            speed_score = (
                round(min(100.0, (min_lat / max(0.01, s["resolved_avg_latency_sec"])) * 100.0), 1)
                if min_lat is not None
                else 0.0
            )
            prec_score = (
                round(min(100.0, (s["resolved_avg_precision"] / max_prec) * 100.0), 1)
                if max_prec is not None
                else 0.0
            )
            if s["tok_eligible"] and min_tok is not None:
                tok_score = round(
                    min(100.0, (min_tok / float(max(1, s["resolved_avg_total_tokens"]))) * 100.0), 1
                )
            else:
                tok_score = 0.0
            res_churn = s["resolved_avg_churn"]
            churn_score = (
                round(100.0 / (1.0 + abs(math.log(res_churn))), 1)
                if res_churn > 0.0
                else 0.0
            )
            rep_div = float(max(1, s["repeats_observed"]))
            hygiene_clean_score = round(
                max(
                    0.0,
                    100.0
                    - ((s["total_regressions"] / rep_div) * 15.0)
                    - ((s.get("total_lint_warnings", 0) / rep_div) * 10.0),
                ),
                1,
            )
            composite_angle_1 = (
                0.45 * pass_score
                + 0.20 * speed_score
                + 0.15 * prec_score
                + 0.10 * tok_score
                + 0.10 * churn_score
            )
            quality_angle_2 = (
                0.65 * pass_score
                + 0.25 * churn_score
                + 0.10 * hygiene_clean_score
            )
            s["speed_score"] = speed_score
            s["prec_score"] = prec_score
            s["tok_score"] = tok_score
            s["churn_score"] = churn_score
            s["hygiene_clean_score"] = hygiene_clean_score
            s["composite_score"] = round(composite_angle_1, 1)
            s["quality_score"] = round(quality_angle_2, 1)

    pareto_ids = compute_pareto_frontier(summaries)
    for s in summaries:
        s["pareto_optimal"] = s["config_id"] in pareto_ids

    summaries.sort(
        key=lambda s: (
            -s["pass_rate_pct"],
            -s.get("composite_score", 0.0),
            s["avg_latency_sec"],
            s["config_id"],
        )
    )
    return summaries


def _escape_md_cell(text: str) -> str:
    return text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ").replace("|", r"\|")


def _format_latency_with_timeouts(avg_latency_sec: float, timed_out_runs: int) -> str:
    if timed_out_runs > 0:
        return f"{avg_latency_sec:.1f}s ({timed_out_runs} ⏱️)"
    return f"{avg_latency_sec:.1f}s"


def _display_name_for_summary(s: dict[str, Any]) -> str:
    default_label = f"{s['tool']} / {s['model']}"
    if s.get("label") and s["label"] != default_label:
        return str(s["label"])
    return str(s["model"])


def _compute_stratified_breakdowns(
    records: list[BenchmarkRunRecord],
    task_catalog: dict[str, dict[str, str]] | None = None,
) -> dict[str, tuple[list[str], dict[tuple[str, str], tuple[int, int]]]]:
    result: dict[str, tuple[list[str], dict[tuple[str, str], tuple[int, int]]]] = {}
    for field_name in ("category", "difficulty", "language"):
        buckets: list[str] = []
        seen_buckets: set[str] = set()
        counts: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
        for r in records:
            tm = _get_task_meta(r.meta.task, task_catalog=task_catalog)
            bval = tm.get(field_name) or "unknown"
            if bval not in seen_buckets:
                seen_buckets.add(bval)
                buckets.append(bval)
            cid = r.meta.config_id or f"{r.meta.tool}:{r.meta.model}"
            counts[(cid, bval)][1] += 1
            if r.correctness.pass_at_1:
                counts[(cid, bval)][0] += 1
        result[field_name] = (
            sorted(buckets),
            {k: (v[0], v[1]) for k, v in counts.items()},
        )
    return result


def _format_failure_summary(failure_counts: dict[str, int]) -> str:
    items = _ordered_failure_items(failure_counts, include_passed=True)
    if not items:
        return "-"
    return ", ".join(f"{k}:{v}" for k, v in items)


_VERIFICATION_ERROR = "verification_error"


def _is_scorable(rec: BenchmarkRunRecord) -> bool:
    return rec.correctness.failure_reason != _VERIFICATION_ERROR


def _compute_run_scope_meta(
    records: list[BenchmarkRunRecord],
    summaries: list[dict[str, Any]],
    task_catalog: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    scorable_records = [r for r in records if _is_scorable(r)]
    total_runs = len(records)
    scorable_runs = len(scorable_records)
    unique_tasks_all: list[str] = []
    seen_tasks: set[str] = set()
    configs_all: set[str] = set()
    by_config_task_all: dict[tuple[str, str], list[BenchmarkRunRecord]] = defaultdict(list)
    for r in records:
        if r.meta.task not in seen_tasks:
            seen_tasks.add(r.meta.task)
            unique_tasks_all.append(r.meta.task)
        cid = r.meta.config_id or f"{r.meta.tool}:{r.meta.model}"
        configs_all.add(cid)
        by_config_task_all[(cid, r.meta.task)].append(r)

    num_tasks = len(unique_tasks_all)
    num_configs_all = len(configs_all)
    scorable_configs = len(summaries)
    max_trials = max((len(v) for v in by_config_task_all.values()), default=0)
    total_timed_out = sum(1 for r in scorable_records if r.economics.timed_out)
    languages = sorted(
        {
            lang
            for tid in unique_tasks_all
            if (lang := _get_task_meta(tid, task_catalog)["language"]) != "unknown"
        }
    )

    if total_runs > 0 and num_tasks * num_configs_all * max_trials == total_runs:
        scope_text = f"{num_tasks} Tasks × {num_configs_all} Configs × {max_trials} Trial(s) = {total_runs} Runs"
    else:
        scope_text = f"{total_runs} Runs ({num_tasks} Tasks · {num_configs_all} Configs · up to {max_trials} Trial(s))"
    if scorable_runs != total_runs:
        scope_text += f" ({scorable_runs} scorable)"

    return {
        "total_runs": total_runs,
        "scorable_runs": scorable_runs,
        "unique_tasks_all": unique_tasks_all,
        "num_tasks": num_tasks,
        "num_configs_all": num_configs_all,
        "scorable_configs": scorable_configs,
        "max_trials": max_trials,
        "total_timed_out": total_timed_out,
        "languages": languages,
        "scope_text": scope_text,
    }


def _exclusion_note(records: list[BenchmarkRunRecord]) -> str:
    excluded = sum(1 for r in records if not _is_scorable(r))
    if excluded == 0:
        return ""
    return (
        f"Excluded from scoring: {excluded} run(s) with verification_error "
        "(environment failure, re-run to retry)."
    )


def _failure_label(rec: BenchmarkRunRecord) -> str:
    c = rec.correctness
    if (
        c.failure_reason == "timeout"
        and c.verification_exit_code == 0
        and c.tests_failed == 0
        and c.tests_passed > 0
    ):
        return "timeout (tests pass)"
    denials = rec.efficiency.hook_denials
    if c.failure_reason == "timeout" and denials > 0:
        return f"timeout ({denials} hook denials)"
    if c.failure_reason == "hook_blocked" and denials > 0:
        return f"hook_blocked ({denials} denials)"
    return c.failure_reason


def _f2p_cell(rec: BenchmarkRunRecord) -> str:
    total = rec.correctness.fail_to_pass_total
    return f"{rec.correctness.fail_to_pass_passed}/{total}" if total > 0 else "-"


_METRIC_FORMULA_ROWS: tuple[tuple[str, str, str], ...] = (
    (
        "Angle 1 Score (Speed & Eng)",
        "pass_at_1, wall_clock_seconds, file_relevance_precision, prompt_tokens, completion_tokens, diff_churn_score",
        "45% Pass@1 + 20% Speed + 15% Precision + 10% Token Efficiency + 10% Diff Surgicality (resolved-only cohort normalization; Token Efficiency requires tok_eligible)",
    ),
    (
        "Angle 2 Score (Accuracy & Quality)",
        "pass_at_1, diff_churn_score, regression_delta, new_linter_warnings",
        "65% Pass@1 + 25% Symmetric 1.0x Churn (100 / (1 + |ln(churn)|)) + 10% Zero-Regression & Lint Hygiene (0% speed/token penalty)",
    ),
    (
        "Pass@1 & 95% Wilson CI",
        "correctness.pass_at_1",
        "resolved / scorable_runs * 100 with Wilson score 95% CI (z = 1.96); multi-trial adds pass@k (any trial passes) and pass^k (all trials pass)",
    ),
    (
        "F2P Pass Rate",
        "correctness.fail_to_pass_passed, correctness.fail_to_pass_total",
        "sum(fail_to_pass_passed) / sum(fail_to_pass_total) * 100 ('-' when total F2P == 0)",
    ),
    (
        "Patch Regression Rate",
        "correctness.regression_delta",
        "count(regression_delta > 0) / scorable_runs * 100 alongside total broken P2P tests sum(regression_delta)",
    ),
    (
        "Diff Churn (Src) & Avg Lines",
        "hygiene.diff_churn_score, hygiene.lines_added, hygiene.lines_deleted",
        "Mean source-only diff churn ratio (1.0x optimal) and mean +added / -deleted lines per scorable run",
    ),
    (
        "Lint Clean Rate",
        "hygiene.new_linter_warnings",
        "count(new_linter_warnings == 0) / scorable_runs * 100 and total warning count (defaults to 0 when --lint-cmd is omitted)",
    ),
    (
        "Dep Hallucinations",
        "hygiene.dependency_hallucination_count",
        "sum(dependency_hallucination_count) across scorable runs",
    ),
    (
        "CPRT ($/Pass) & Avg Cost / Run",
        "economics.estimated_cost_usd, economics.telemetry_source",
        "CPRT = sum(estimated_cost_usd) / resolved ('N/A' when resolved == 0; '(est.)' when cprt_eligible is false). Avg Cost = sum / scorable_runs",
    ),
    (
        "Effective Tokens / Pass (All Attempts)",
        "economics.prompt_tokens, economics.completion_tokens, economics.telemetry_source",
        "sum(prompt_tokens + completion_tokens across all scorable attempts) / resolved ('N/A' when resolved == 0; '(est.)' when cprt_eligible is false)",
    ),
    (
        "Avg Tokens (In/Out), In/Out Ratio & Cache Hit",
        "economics.prompt_tokens, economics.completion_tokens, economics.cache_read_tokens, economics.uncached_input_tokens",
        "Ratio = sum(prompt_tokens) / sum(completion_tokens) ('N/A' when completion sum == 0); Cache Hit = sum(cache_read_tokens) / sum(prompt_tokens) * 100",
    ),
    (
        "Telemetry Provenance & Eligibility",
        "economics.telemetry_source, economics.cost_source",
        "tok_eligible requires every resolved run measured (not estimated/missing); cprt_eligible requires every scorable run measured (also required for Pareto frontier)",
    ),
    (
        "Agentic Trajectory & Failure Modes",
        "efficiency.total_turns, files_inspected, files_edited, file_relevance_precision, patch_application_failures, error_self_correction_ratio, hook_denials, correctness.failure_reason",
        "Per-run means/totals and 9-state canonical failure breakdown; runs with verification_error are excluded from Tiers 1-3 scoring and listed in Tier 4.1",
    ),
    (
        "Latency P50 / P95 / Means & Timeouts",
        "economics.wall_clock_seconds, economics.timed_out",
        "R-7 linear-interpolated percentiles pos = (q / 100) * (n - 1) matching statistics.median at P50; Resolved Mean vs All-Runs Mean; Timeout Rate = timed_out / scorable_runs * 100",
    ),
    (
        "Thinking Split, Context (T1 / Peak) & Tool Mix",
        "economics.thinking_tokens, economics.turn1_prompt_tokens, economics.peak_prompt_tokens, efficiency.tool_calls_{read,edit,bash,other}",
        "thinking_tokens tracks reasoning tokens already included in normalized completion_tokens; Turn-1 and Peak per-turn prompt context plus R/E/B tool-call mix render '-' on legacy pre-v1.6 archives",
    ),
    (
        "Cache-Write Provenance & Verified-on-Timeout",
        "economics.cache_write_unmeasured, economics.estimated_cache_write_tokens, economics.cache_creation_1h_tokens, correctness.verification_exit_code",
        "cache_write_unmeasured flags Anthropic runs lacking cache_creation_tokens with lower-bound delta cache_read estimates (opt-in sensitivity via --estimate-unmeasured-cache-writes --cache-write-ttl 5m|1h); (+K verified on timeout) stays diagnostic while pass_at_1 remains False",
    ),
)


def _render_metric_formulas_md() -> list[str]:
    lines: list[str] = [
        "### 4.3 Metric Formulas & Field Mapping",
        "",
        "| Metric | `results.jsonl` Source Field(s) | Formula & Edge-Case Rules |",
        "| :--- | :--- | :--- |",
    ]
    for metric, fields_str, formula in _METRIC_FORMULA_ROWS:
        lines.append(
            f"| **{_escape_md_cell(metric)}** | `{_escape_md_cell(fields_str)}` | {_escape_md_cell(formula)} |"
        )
    lines.extend(
        [
            "",
            "*Provenance & Exclusion Notes: Runs with `failure_reason == \"verification_error\"` are excluded from Tiers 1–3 scoring and retained in `### 4.1 Per-Task Run Matrix`. `new_linter_warnings` defaults to `0` when `--lint-cmd` is not configured. Percentiles use R-7 linear interpolation (`pos = (q / 100) * (n - 1)`).*",
        ]
    )
    return lines


def _build_markdown_report(
    records: list[BenchmarkRunRecord],
    summaries: list[dict[str, Any]],
    task_catalog: dict[str, dict[str, str]] | None = None,
) -> str:
    ordered = _sorted_summaries_by_angle1(summaries)
    resolved_summaries = [s for s in ordered if s["resolved"] > 0]
    winner_a1 = (
        min(
            resolved_summaries,
            key=lambda s: (
                -s.get("composite_score", 0.0),
                -s["pass_rate_pct"],
                s["avg_latency_sec"],
                s["config_id"],
            ),
        )
        if resolved_summaries
        else None
    )
    winner_a2 = (
        min(
            resolved_summaries,
            key=lambda s: (
                -s.get("quality_score", 0.0),
                -s["pass_rate_pct"],
                s["avg_latency_sec"],
                s["config_id"],
            ),
        )
        if resolved_summaries
        else None
    )
    has_repeats = any(s.get("repeats_observed", 1) > 1 for s in ordered)
    scope_meta = _compute_run_scope_meta(records, summaries, task_catalog=task_catalog)

    scope_parts = [f"**Scope**: {_escape_md_cell(scope_meta['scope_text'])}"]
    if scope_meta["languages"]:
        lang_list = ", ".join(f"`{_escape_md_cell(lang)}`" for lang in scope_meta["languages"])
        scope_parts.append(f"**Languages**: {lang_list}")
    scope_parts.append(f"**Timeouts**: `{scope_meta['total_timed_out']} Timeout(s)`")

    lines: list[str] = [
        "# 🏆 SWE AI Benchmark Report (`swe-ai-bench`)",
        "",
        f"**Total Runs Executed**: `{scope_meta['total_runs']}` | **Distinct Configurations**: `{len(summaries)}`",
        " | ".join(scope_parts),
        "",
    ]
    exclusion_note = _exclusion_note(records)
    if exclusion_note:
        lines.extend([f"> ⚠️ {exclusion_note}", ""])

    # ── Tier 1: Executive Verdict ────────────────────────────────────────────
    lines.extend(["---", "", "## 1. Executive Verdict", ""])
    if ordered:
        if winner_a1 and winner_a2:
            w1_name = _escape_md_cell(_display_name_for_summary(winner_a1))
            w2_name = _escape_md_cell(_display_name_for_summary(winner_a2))
            w1_cprt = (
                f"${winner_a1['cprt_usd']:.4f}" + (" (est.)" if not winner_a1["cprt_eligible"] else "")
                if winner_a1["cprt_usd"] is not None
                else "N/A"
            )
            w2_reg = winner_a2["total_regressions"]
            w2_reg_label = f"{w2_reg} regression{'' if w2_reg == 1 else 's'}"
            lines.extend(
                [
                    f"- **⚡ Engineering & Speed Winner** (`Angle 1: {winner_a1['composite_score']}/100`): "
                    f"**`{w1_name}`** (`{_escape_md_cell(winner_a1['tool'])}`) — "
                    f"Pass@1 **{winner_a1['pass_rate_pct']}%** ({winner_a1['resolved']}/{winner_a1['runs']}), "
                    f"P50 / P95 **{winner_a1['p50_latency_sec']:.1f}s / {winner_a1['p95_latency_sec']:.1f}s**, "
                    f"CPRT **{w1_cprt}**, Cache Hit **{winner_a1['avg_cache_hit_pct']:.1f}%**.",
                    f"- **💎 Pure Accuracy + Code Quality Winner** (`Angle 2: {winner_a2['quality_score']}/100`): "
                    f"**`{w2_name}`** (`{_escape_md_cell(winner_a2['tool'])}`) — "
                    f"Pass@1 **{winner_a2['pass_rate_pct']}%** ({winner_a2['resolved']}/{winner_a2['runs']}), "
                    f"{winner_a2['regression_rate_pct']:.1f}% reg rate ({w2_reg_label}), "
                    f"Resolved Churn **{winner_a2['resolved_avg_churn']:.2f}x**, "
                    f"Lint Clean **{winner_a2['lint_clean_rate_pct']:.1f}%**.",
                    "",
                ]
            )
        else:
            lines.extend(
                [
                    "> **No configuration resolved any task.** Cohort-relative sub-scores, CPRT, Effective Tokens / Pass, and Resolved Mean latency are reported as `N/A` until at least one run resolves.",
                    "",
                ]
            )
    else:
        lines.extend(["> **No scorable configurations available.**", ""])

    # Tier 1.1: Executive Leaderboard
    lines.extend(["### 1.1 Executive Leaderboard", ""])
    if has_repeats:
        lines.extend(
            [
                "| Configuration | Angle 1 / Angle 2 | Pass@1 (95% CI) | pass@k / pass^k | CPRT ($/Pass) | Latency P50 / P95 | Cache Hit | Churn · Reg Rate | Failure Breakdown |",
                "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |",
            ]
        )
    else:
        lines.extend(
            [
                "| Configuration | Angle 1 / Angle 2 | Pass@1 (95% CI) | CPRT ($/Pass) | Latency P50 / P95 | Cache Hit | Churn · Reg Rate | Failure Breakdown |",
                "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |",
            ]
        )
    for s in ordered:
        disp = _escape_md_cell(_display_name_for_summary(s))
        tool_esc = _escape_md_cell(s["tool"])
        cfg_cell = f"**`{disp}`** (`{tool_esc}`)"
        if s.get("pareto_optimal"):
            cfg_cell += " ⭐ Pareto"
        cprt_val = f"${s['cprt_usd']:.4f}" if s["cprt_usd"] is not None else "N/A"
        if s["cprt_usd"] is not None and not s["cprt_eligible"]:
            cprt_val += " (est.)"
        lat_cell = (
            f"{s['p50_latency_sec']:.1f}s / {s['p95_latency_sec']:.1f}s ({s['timed_out_runs']} ⏱️)"
            if s.get("timed_out_runs", 0) > 0
            else f"{s['p50_latency_sec']:.1f}s / {s['p95_latency_sec']:.1f}s"
        )
        pass_cell = (
            f"**{s['pass_rate_pct']}%** ({s['resolved']}/{s['runs']}) "
            f"`[{s['pass_ci95_low_pct']}%, {s['pass_ci95_high_pct']}%]`"
        )
        fail_str = _escape_md_cell(_format_compact_failure_summary(s["failure_counts"]))
        churn_reg = f"{s['avg_churn']:.2f}x · {s['regression_rate_pct']:.1f}%"
        if has_repeats:
            rep_cell = f"{s['pass_at_k_pct']}% / {s['pass_pow_k_pct']}%"
            lines.append(
                f"| {cfg_cell} | **`{s['composite_score']}`** / **`{s['quality_score']}`** | "
                f"{pass_cell} | {rep_cell} | **{cprt_val}** | {lat_cell} | "
                f"{s['avg_cache_hit_pct']:.1f}% | {churn_reg} | `{fail_str}` |"
            )
        else:
            lines.append(
                f"| {cfg_cell} | **`{s['composite_score']}`** / **`{s['quality_score']}`** | "
                f"{pass_cell} | **{cprt_val}** | {lat_cell} | "
                f"{s['avg_cache_hit_pct']:.1f}% | {churn_reg} | `{fail_str}` |"
            )

    # Tier 1.2: Normalized Sub-Score Breakdown (0-100)
    lines.extend(
        [
            "",
            "### 1.2 Normalized Sub-Score Breakdown (0-100)",
            "",
            "| Configuration (Tool) | Pass@1 | Diff Churn (1.0x) | Hygiene | Speed | Precision | Tokens |",
            "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
        ]
    )
    for s in ordered:
        disp = _escape_md_cell(_display_name_for_summary(s))
        tool_esc = _escape_md_cell(s["tool"])
        if not s["has_resolved_scores"]:
            churn_s = hyg_s = spd_s = prec_s = tok_s = "`N/A`"
        else:
            churn_s = f"`{s['churn_score']:.0f}%`"
            hyg_s = f"`{s['hygiene_clean_score']:.0f}%`"
            spd_s = f"`{s['speed_score']:.0f}%`"
            prec_s = f"`{s['prec_score']:.0f}%`"
            tok_s = f"`{s['tok_score']:.0f}%`" if s["tok_eligible"] else "`N/A (est.)`"
        lines.append(
            f"| `{disp}` (`{tool_esc}`) | `{s['pass_rate_pct']}%` | {churn_s} | {hyg_s} | {spd_s} | {prec_s} | {tok_s} |"
        )

    # ── Tier 2: Four-Pillar Breakdown ────────────────────────────────────────
    lines.extend(
        [
            "",
            "---",
            "",
            "## 2. Four-Pillar Breakdown",
            "",
            "### 2.1 Outcome & Code Quality",
            "",
            "| Configuration | Pass@1 | F2P Pass Rate | Patch Regression Rate | Diff Churn (Src) | Lint Clean | Dep Halluc. |",
            "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
        ]
    )
    for s in ordered:
        disp = _escape_md_cell(_display_name_for_summary(s))
        tool_esc = _escape_md_cell(s["tool"])
        f2p_str = (
            f"{s['f2p_pass_rate_pct']:.1f}% ({s['f2p_passed_total']}/{s['f2p_total']})"
            if s["f2p_pass_rate_pct"] is not None
            else "-"
        )
        reg_str = f"{s['regression_rate_pct']:.1f}% ({s['regression_runs']}/{s['runs']} · {s['total_regressions']} P2P)"
        churn_str = f"{s['avg_churn']:.2f}x (+{s['avg_lines_added']:.1f} / -{s['avg_lines_deleted']:.1f})"
        lint_str = f"{s['lint_clean_rate_pct']:.1f}% ({s['total_lint_warnings']}w)"
        vto_n = int(s.get("verified_patch_on_timeout_runs", 0))
        pass_21 = f"**{s['pass_rate_pct']}%** ({s['resolved']}/{s['runs']})" + (
            f" (+{vto_n} verified on timeout)" if vto_n > 0 else ""
        )
        lines.append(
            f"| `{disp}` (`{tool_esc}`) | {pass_21} | "
            f"{f2p_str} | {reg_str} | {churn_str} | {lint_str} | {s['total_dep_hallucinations']} |"
        )
    lines.extend(
        [
            "",
            "*Note: `Lint Clean` measures scorable runs with `new_linter_warnings == 0`; `new_linter_warnings` defaults to `0` when `--lint-cmd` is not configured.*",
            "",
            "### 2.2 Cost & Token Efficiency",
            "",
            "| Configuration | CPRT ($/Pass) | Avg Cost / Run | Effective Tokens / Pass (All Attempts) | Avg Tokens (In / Out) | In / Out Ratio | Cache Hit | Source |",
            "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |",
        ]
    )
    for s in ordered:
        disp = _escape_md_cell(_display_name_for_summary(s))
        tool_esc = _escape_md_cell(s["tool"])
        cprt_val = f"${s['cprt_usd']:.4f}" if s["cprt_usd"] is not None else "N/A"
        if s["cprt_usd"] is not None and not s["cprt_eligible"]:
            cprt_val += " (est.)"
        eff_tok = (
            _format_compact_tokens(s["effective_tokens_per_pass"])
            + (" (est.)" if not s["cprt_eligible"] else "")
            if s["effective_tokens_per_pass"] is not None
            else "N/A"
        )
        avg_think = int(s.get("avg_thinking_tokens", 0))
        think_suffix = f" (think {_format_compact_tokens(avg_think)})" if avg_think > 0 else ""
        avg_tok_io = (
            f"{_format_compact_tokens(s['avg_prompt_tokens'])} / "
            f"{_format_compact_tokens(s['avg_completion_tokens'])}{think_suffix}"
        )
        ratio_str = f"{s['token_in_out_ratio']:.1f}:1" if s["token_in_out_ratio"] is not None else "N/A"
        cache_str = (
            f"{s['avg_cache_hit_pct']:.1f}% "
            f"({_format_compact_tokens(s['avg_uncached_input_tokens'])} uncached)"
        )
        prov_str = _escape_md_cell(
            f"{', '.join(s['telemetry_sources'])} / {', '.join(s['cost_sources'])}"
        )
        cw_unmeasured_n = int(s.get("cache_write_unmeasured_runs", 0))
        cw_est_total = int(s.get("total_estimated_cache_write_tokens", 0))
        cw_note = (
            f" ⚠ CW unmeasured (≥{_format_compact_tokens(cw_est_total)})"
            if cw_est_total > 0
            else " ⚠ CW unmeasured"
        ) if cw_unmeasured_n > 0 else ""
        lines.append(
            f"| `{disp}` (`{tool_esc}`) | {cprt_val} | ${s['avg_cost_usd']:.4f} | "
            f"{eff_tok} | {avg_tok_io} | {ratio_str} | {cache_str} | `{prov_str}`{cw_note} |"
        )

    lines.extend(
        [
            "",
            "### 2.3 Agentic Trajectory & Navigation",
            "",
            "| Configuration | Avg Turns | Files (Insp / Edit) | File Precision | Patch Apply Fails | Error Self-Correction | Hook Denials | Context (T1 / Peak) | Tool Mix (R/E/B) | Failure Modes (9-State) |",
            "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |",
        ]
    )
    for s in ordered:
        disp = _escape_md_cell(_display_name_for_summary(s))
        tool_esc = _escape_md_cell(s["tool"])
        fail_full = _escape_md_cell(_format_failure_summary(s["failure_counts"]))
        ctx_str = (
            f"{_format_compact_tokens(s['avg_turn1_prompt_tokens'])} / "
            f"{_format_compact_tokens(s['avg_peak_prompt_tokens'])}"
            if s.get("has_context_metrics")
            else "-"
        )
        mix_str = (
            f"{s['avg_tool_reads']:.1f}/{s['avg_tool_edits']:.1f}/{s['avg_tool_bash']:.1f}"
            if s.get("has_tool_mix_metrics")
            else "-"
        )
        lines.append(
            f"| `{disp}` (`{tool_esc}`) | {s['avg_turns']:.1f} | "
            f"{s['avg_files_inspected']:.1f} / {s['avg_files_edited']:.1f} | "
            f"{s['avg_precision']:.2f} | {s['total_patch_failures']} | "
            f"{s['avg_self_correction']:.2f} | {s['total_hook_denials']} | "
            f"{ctx_str} | {mix_str} | `{fail_full}` |"
        )

    lines.extend(
        [
            "",
            "### 2.4 Latency & Wall-Clock Speed",
            "",
            "| Configuration | Median (P50) | P95 | Resolved Mean | All-Runs Mean | Timeouts |",
            "| :--- | :---: | :---: | :---: | :---: | :---: |",
        ]
    )
    for s in ordered:
        disp = _escape_md_cell(_display_name_for_summary(s))
        tool_esc = _escape_md_cell(s["tool"])
        res_mean = f"{s['resolved_avg_latency_sec']:.1f}s" if s["has_resolved_scores"] else "N/A"
        lines.append(
            f"| `{disp}` (`{tool_esc}`) | {s['p50_latency_sec']:.1f}s | {s['p95_latency_sec']:.1f}s | "
            f"{res_mean} | {s['avg_latency_sec']:.1f}s | {s['timed_out_runs']} ({s['timeout_rate_pct']:.1f}%) |"
        )

    # ── Tier 3: Cross-Axis Comparisons & Stratified Slices ───────────────────
    by_tool: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in ordered:
        by_tool[s["tool"]].append(s)

    lines.extend(
        [
            "",
            "---",
            "",
            "## 3. Cross-Axis Comparisons & Stratified Slices",
            "",
            "### 3.1 Axis 1: Model-vs-Model (Same Tool)",
            "",
            "*Isolates foundation model reasoning, speed, and cost under identical tool harness scaffolding.*",
            "",
        ]
    )
    for tool, tool_runs in sorted(by_tool.items()):
        lines.append(f"#### Tool Harness: `{_escape_md_cell(tool)}`")
        lines.append(
            "| Config / Model | Angle 1 | Angle 2 | Pass@1 | P50 / P95 | Avg Turns | CPRT ($/Pass) | Eff. Tokens / Pass | Churn |"
        )
        lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
        for tr in tool_runs:
            cprt_str = f"${tr['cprt_usd']:.4f}" if tr["cprt_usd"] is not None else "N/A"
            if tr["cprt_usd"] is not None and not tr["cprt_eligible"]:
                cprt_str += " (est.)"
            eff_tok_str = (
                _format_compact_tokens(tr["effective_tokens_per_pass"])
                + (" (est.)" if not tr["cprt_eligible"] else "")
                if tr["effective_tokens_per_pass"] is not None
                else "N/A"
            )
            disp = _escape_md_cell(_display_name_for_summary(tr))
            lines.append(
                f"| `{disp}` | **{tr['composite_score']}** | **{tr['quality_score']}** | "
                f"{tr['pass_rate_pct']}% | {tr['p50_latency_sec']:.1f}s / {tr['p95_latency_sec']:.1f}s | "
                f"{tr['avg_turns']:.1f} | {cprt_str} | {eff_tok_str} | {tr['avg_churn']:.2f}x |"
            )
        lines.append("")

    by_canonical: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in ordered:
        by_canonical[s["canonical_model"]].append(s)

    lines.extend(
        [
            "### 3.2 Axis 2: Cross-Tool (Same Model)",
            "",
            "*Isolates agentic harness context indexing, patch precision, and token overhead holding the canonical base LLM constant.*",
            "",
        ]
    )
    for canon_model, model_runs in sorted(by_canonical.items()):
        lines.append(f"#### Foundation Model: `{_escape_md_cell(canon_model)}`")
        lines.append(
            "| Tool Harness | Config / Model | Pass@1 | P50 Lat | Avg Turns | File Precision | Cache Hit % | CPRT ($/Pass) | Churn |"
        )
        lines.append("| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
        for mr in model_runs:
            cprt_str = f"${mr['cprt_usd']:.4f}" if mr["cprt_usd"] is not None else "N/A"
            if mr["cprt_usd"] is not None and not mr["cprt_eligible"]:
                cprt_str += " (est.)"
            disp = _escape_md_cell(_display_name_for_summary(mr))
            lines.append(
                f"| `{_escape_md_cell(mr['tool'])}` | `{disp}` | {mr['pass_rate_pct']}% | "
                f"{mr['p50_latency_sec']:.1f}s | {mr['avg_turns']:.1f} | {mr['avg_precision']:.2f} | "
                f"{mr['avg_cache_hit_pct']:.1f}% | {cprt_str} | {mr['avg_churn']:.2f}x |"
            )
        lines.append("")

    strat = _compute_stratified_breakdowns([r for r in records if _is_scorable(r)], task_catalog=task_catalog)
    lines.extend(
        [
            "### 3.3 Stratified Breakdown (Category, Difficulty & Language)",
            "",
        ]
    )
    for dim_key, dim_title in (
        ("difficulty", "By Difficulty"),
        ("category", "By Category"),
        ("language", "By Language"),
    ):
        buckets, counts = strat[dim_key]
        if not buckets:
            continue
        lines.append(f"#### {dim_title}")
        header = "| Config (`Tool`) | " + " | ".join(_escape_md_cell(b) for b in buckets) + " |"
        sep = "| :--- | " + " | ".join(":---:" for _ in buckets) + " |"
        lines.append(header)
        lines.append(sep)
        for s in ordered:
            cid = s["config_id"]
            disp = _escape_md_cell(_display_name_for_summary(s))
            cells = []
            for b in buckets:
                res_n, tot_n = counts.get((cid, b), (0, 0))
                if tot_n == 0:
                    cells.append("-")
                else:
                    pct = round((res_n / float(tot_n)) * 100.0, 1)
                    cells.append(f"{pct}% ({res_n}/{tot_n})")
            lines.append(f"| `{disp}` (`{_escape_md_cell(s['tool'])}`) | " + " | ".join(cells) + " |")
        lines.append("")

    # ── Tier 4: Granular Details & Appendix ──────────────────────────────────
    lines.extend(
        [
            "---",
            "",
            "## 4. Granular Details & Appendix",
            "",
            "### 4.1 Per-Task Run Matrix",
            "",
            "| Run ID | Task | Config | Status | Failure Reason | F2P | Reg | Latency | Turns | Files (I/E) · Prec | Tokens (In / Out) | Cache | Telemetry | Diff · Churn | Cost |",
            "| :--- | :--- | :--- | :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- | :---: | :---: |",
        ]
    )
    for r in records:
        badge = "PASS" if r.correctness.pass_at_1 else "FAIL"
        badge_cell = f"**{badge}** (⏱️ TIMEOUT)" if r.economics.timed_out else f"**{badge}**"
        tm = _get_task_meta(r.meta.task, task_catalog=task_catalog)
        hover_raw = f"{tm['title']}: {tm['summary']} ({tm['criteria']})".replace("\r", " ").replace("\n", " ")
        hover_title = html.escape(hover_raw).replace("|", "&#124;")
        task_label_safe = html.escape(r.meta.task.replace("\r", " ").replace("\n", " ")).replace("|", "&#124;")
        task_cell = f'<abbr title="{hover_title}"><code>{task_label_safe}</code></abbr>'
        cfg_cell = f"`{_escape_md_cell(r.meta.tool)}` · `{_escape_md_cell(r.meta.model)}` · t{r.meta.trial_index}"
        tok_think = (
            f" (think {_format_compact_tokens(r.economics.thinking_tokens)})"
            if r.economics.thinking_tokens > 0
            else ""
        )
        tok_cell = (
            f"{_format_compact_tokens(r.economics.prompt_tokens)} / "
            f"{_format_compact_tokens(r.economics.completion_tokens)}{tok_think}"
        )
        files_cell = (
            f"{r.efficiency.files_inspected}/{r.efficiency.files_edited} · "
            f"{r.efficiency.file_relevance_precision:.2f}"
        )
        diff_cell = f"+{r.hygiene.lines_added}/-{r.hygiene.lines_deleted} · {r.hygiene.diff_churn_score:.2f}x"
        lines.append(
            f"| `{_escape_md_cell(r.benchmark_run_id)}` | {task_cell} | {cfg_cell} | {badge_cell} | "
            f"`{_escape_md_cell(_failure_label(r))}` | {_f2p_cell(r)} | {r.correctness.regression_delta} | "
            f"{r.economics.wall_clock_seconds:.1f}s | {r.efficiency.total_turns} | {files_cell} | "
            f"{tok_cell} | {round(r.economics.cache_hit_rate * 100.0, 1):.1f}% | "
            f"`{_escape_md_cell(r.economics.telemetry_source)}` | {diff_cell} | ${r.economics.estimated_cost_usd:.4f} |"
        )

    lines.extend(
        [
            "",
            "### 4.2 Benchmark Task Catalog",
            "",
            "| Task ID | Category | Difficulty | Language | Title & Summary | Target Files | Acceptance Criteria |",
            "| :--- | :---: | :---: | :---: | :--- | :--- | :--- |",
        ]
    )
    for tid in scope_meta["unique_tasks_all"]:
        tm = _get_task_meta(tid, task_catalog=task_catalog)
        lines.append(
            f"| `{_escape_md_cell(tid)}` | `{_escape_md_cell(tm['category'])}` | **{_escape_md_cell(tm['difficulty'])}** | "
            f"`{_escape_md_cell(tm['language'])}` | **{_escape_md_cell(tm['title'])}** — {_escape_md_cell(tm['summary'])} | "
            f"`{_escape_md_cell(tm['files'])}` | {_escape_md_cell(tm['criteria'])} |"
        )

    lines.append("")
    lines.extend(_render_metric_formulas_md())
    lines.append("")
    return "\n".join(lines)


def _render_task_hover_badge(
    task_id: str,
    task_catalog: dict[str, dict[str, str]] | None = None,
) -> str:
    tm = _get_task_meta(task_id, task_catalog=task_catalog)
    diff_slug = re.sub(r"[^a-z0-9_-]+", "-", tm["difficulty"].lower()).strip("-") or "standard"
    return (
        f'<div class="task-hover-wrap">'
        f'  <code class="task-code">{html.escape(task_id, quote=True)}</code>'
        f'  <span class="info-dot" aria-label="Task description">ⓘ</span>'
        f'  <div class="task-tooltip" role="tooltip">'
        f'    <div class="tt-header">'
        f'      <span class="tt-id">{html.escape(tm["short_id"], quote=True)}</span>'
        f'      <span class="tt-diff diff-{diff_slug}">{html.escape(tm["difficulty"], quote=True)}</span>'
        f'    </div>'
        f'    <div class="tt-title">{html.escape(tm["title"], quote=True)}</div>'
        f'    <div class="tt-summary">{html.escape(tm["summary"], quote=True)}</div>'
        f'    <div class="tt-meta"><strong>Category:</strong> {html.escape(tm["category"], quote=True)} · <strong>Lang:</strong> {html.escape(tm["language"], quote=True)}</div>'
        f'    <div class="tt-meta"><strong>Files:</strong> <code>{html.escape(tm["files"], quote=True)}</code></div>'
        f'    <div class="tt-meta"><strong>Gate:</strong> {html.escape(tm["criteria"], quote=True)}</div>'
        f'  </div>'
        f'</div>'
    )


def _render_pareto_svg(
    summaries: list[dict[str, Any]],
    palette: list[str],
) -> str:
    eligible = [
        (idx, s)
        for idx, s in enumerate(summaries)
        if s["resolved"] > 0 and s["cprt_usd"] is not None and s["cprt_eligible"]
    ]
    if not eligible:
        return '<p class="pareto-empty">No eligible configurations with measured telemetry and resolved tasks to plot on the Pareto frontier.</p>'

    w, h = 640.0, 280.0
    pad_l, pad_r, pad_t, pad_b = 62.0, 26.0, 24.0, 44.0
    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b

    cprts = [float(s["cprt_usd"]) for _, s in eligible]
    min_cprt, max_cprt = min(cprts), max(cprts)
    if abs(max_cprt - min_cprt) < 1e-12:
        x_lo = max(0.0, min_cprt * 0.8)
        x_hi = max(0.01, min_cprt * 1.2)
    else:
        margin = (max_cprt - min_cprt) * 0.1
        x_lo = max(0.0, min_cprt - margin)
        x_hi = max_cprt + margin

    def _x(cprt_val: float) -> float:
        return pad_l + ((cprt_val - x_lo) / max(1e-9, x_hi - x_lo)) * plot_w

    def _y(pass_pct: float) -> float:
        return pad_t + plot_h - (max(0.0, min(100.0, pass_pct)) / 100.0) * plot_h

    grid_lines: list[str] = []
    for pct in (0, 25, 50, 75, 100):
        yy = _y(float(pct))
        grid_lines.append(
            f'<line x1="{pad_l:.1f}" y1="{yy:.1f}" x2="{w - pad_r:.1f}" y2="{yy:.1f}" stroke="#334155" stroke-dasharray="3,3" stroke-width="1"/>'
            f'<text x="{pad_l - 8:.1f}" y="{yy + 4:.1f}" fill="#94a3b8" font-size="10.5" text-anchor="end">{pct}%</text>'
        )

    for tick_idx in range(5):
        xv = x_lo + (x_hi - x_lo) * (tick_idx / 4.0)
        xx = _x(xv)
        grid_lines.append(
            f'<line x1="{xx:.1f}" y1="{pad_t:.1f}" x2="{xx:.1f}" y2="{h - pad_b:.1f}" stroke="#334155" stroke-dasharray="3,3" stroke-width="1"/>'
            f'<text x="{xx:.1f}" y="{h - pad_b + 16:.1f}" fill="#94a3b8" font-size="10.5" text-anchor="middle">${xv:.3f}</text>'
        )

    pareto_pts = sorted(
        [(idx, s) for idx, s in eligible if s.get("pareto_optimal")],
        key=lambda item: (float(item[1]["cprt_usd"]), float(item[1]["pass_rate_pct"])),
    )
    frontier_poly = ""
    if len(pareto_pts) >= 2:
        pts_str = " ".join(
            f"{_x(float(s['cprt_usd'])):.1f},{_y(float(s['pass_rate_pct'])):.1f}"
            for _, s in pareto_pts
        )
        frontier_poly = (
            f'<polyline fill="none" stroke="#38bdf8" stroke-width="2" stroke-dasharray="6,4" points="{pts_str}"/>'
        )

    circles: list[str] = []
    for idx, s in eligible:
        color = palette[idx % len(palette)]
        cx = _x(float(s["cprt_usd"]))
        cy = _y(float(s["pass_rate_pct"]))
        is_p = bool(s.get("pareto_optimal"))
        r_px = 7 if is_p else 5
        stroke = "#f8fafc" if is_p else color
        disp = html.escape(_display_name_for_summary(s))
        tip = html.escape(
            f"{_display_name_for_summary(s)} ({s['tool']}): Pass@1={s['pass_rate_pct']}%, CPRT=${s['cprt_usd']:.4f}"
            + (" [Pareto]" if is_p else "")
        )
        circles.append(
            f'<g><circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r_px}" fill="{color}" stroke="{stroke}" stroke-width="2">'
            f"<title>{tip}</title></circle>"
            f'<text x="{cx + 9:.1f}" y="{cy + 4:.1f}" fill="#e2e8f0" font-size="10.5">{disp}</text></g>'
        )

    return (
        f'<svg viewBox="0 0 {int(w)} {int(h)}" width="100%" role="img" aria-label="Accuracy vs CPRT Pareto Frontier" '
        f'style="max-width:680px;background:#0b1120;border:1px solid #334155;border-radius:8px;">'
        f'{"".join(grid_lines)}'
        f'<line x1="{pad_l:.1f}" y1="{h - pad_b:.1f}" x2="{w - pad_r:.1f}" y2="{h - pad_b:.1f}" stroke="#64748b" stroke-width="1.5"/>'
        f'<line x1="{pad_l:.1f}" y1="{pad_t:.1f}" x2="{pad_l:.1f}" y2="{h - pad_b:.1f}" stroke="#64748b" stroke-width="1.5"/>'
        f'{frontier_poly}'
        f'{"".join(circles)}'
        f'<text x="{pad_l + plot_w / 2:.1f}" y="{h - 8:.1f}" fill="#cbd5e1" font-size="11.5" text-anchor="middle">CPRT ($ / Resolved Task, Lower = Better)</text>'
        f'<text x="16" y="{pad_t + plot_h / 2:.1f}" fill="#cbd5e1" font-size="11.5" text-anchor="middle" transform="rotate(-90 16 {pad_t + plot_h / 2:.1f})">Pass@1 (%)</text>'
        f"</svg>"
    )


def _render_failure_bars_html(failure_counts: dict[str, int], total_runs: int) -> str:
    items = [
        (state, cnt)
        for state, cnt in _ordered_failure_items(failure_counts, include_passed=True)
        if state != _VERIFICATION_ERROR
    ]
    scorable_total = sum(cnt for _, cnt in items)
    if total_runs <= 0 or scorable_total <= 0:
        return '<span class="muted">-</span>'

    segments: list[str] = []
    for state, cnt in items:
        pct = (cnt / float(scorable_total)) * 100.0
        color = _FAILURE_REASON_COLORS.get(state, _FAILURE_REASON_FALLBACK_COLOR)
        title = html.escape(f"{state}: {cnt}/{scorable_total} ({pct:.1f}%)", quote=True)
        segments.append(
            f'<span class="fail-seg" style="width:{pct:.2f}%;background:{color};" title="{title}"></span>'
        )
    counts_text = html.escape(", ".join(f"{st}:{cnt}" for st, cnt in items), quote=True)
    return (
        f'<div class="fail-bar-wrap">'
        f'<div class="fail-bar">{"".join(segments)}</div>'
        f'<div class="fail-counts">{counts_text}</div>'
        f"</div>"
    )


def _render_latency_strip_html(summary: dict[str, Any], scale_max: float) -> str:
    min_v = float(summary.get("min_latency_sec", 0.0))
    p50_v = float(summary.get("p50_latency_sec", 0.0))
    mean_v = float(summary.get("avg_latency_sec", 0.0))
    p95_v = float(summary.get("p95_latency_sec", 0.0))
    max_v = float(summary.get("max_latency_sec", 0.0))

    def _clamp(val: float, lo: float, hi: float) -> float:
        return max(lo, min(hi, val))

    if scale_max <= 0.0:
        left = 0.0
        span_width = 0.0
        p50_pct = 0.0
        mean_pct = 0.0
        p95_pct = 0.0
    else:
        left = _clamp((min_v / scale_max) * 100.0, 0.0, 100.0)
        right = _clamp((p95_v / scale_max) * 100.0, left, 100.0)
        span_width = min(100.0 - left, max(1.0, right - left))
        p50_pct = _clamp((p50_v / scale_max) * 100.0, 0.0, 99.5)
        mean_pct = _clamp((mean_v / scale_max) * 100.0, 0.0, 99.5)
        p95_pct = _clamp((p95_v / scale_max) * 100.0, 0.0, 99.5)

    tip = html.escape(
        f"Min {min_v:.1f}s · P50 {p50_v:.1f}s · Mean {mean_v:.1f}s · P95 {p95_v:.1f}s · Max {max_v:.1f}s",
        quote=True,
    )
    return (
        f'<div class="lat-strip" title="{tip}">'
        f'<div class="lat-span" style="left:{left:.2f}%;width:{span_width:.2f}%;"></div>'
        f'<span class="lat-mark lat-p50" style="left:{p50_pct:.2f}%;"></span>'
        f'<span class="lat-mark lat-mean" style="left:{mean_pct:.2f}%;"></span>'
        f'<span class="lat-mark lat-p95" style="left:{p95_pct:.2f}%;"></span>'
        f"</div>"
    )


def _render_pillar_tables_html(summaries: list[dict[str, Any]]) -> str:
    p1_rows: list[str] = []
    p2_rows: list[str] = []
    p3_rows: list[str] = []
    p4_rows: list[str] = []
    scale_max = max((float(s.get("max_latency_sec", 0.0)) for s in summaries), default=0.0)

    for s in summaries:
        disp = html.escape(_display_name_for_summary(s), quote=True)
        tool_esc = html.escape(s["tool"], quote=True)
        cfg_cell = f'<code>{disp}</code> <span class="pill tool">{tool_esc}</span>'

        # Pillar 2.1: Outcome & Code Quality
        f2p_str = (
            f"{s['f2p_pass_rate_pct']:.1f}% ({s['f2p_passed_total']}/{s['f2p_total']})"
            if s["f2p_pass_rate_pct"] is not None
            else "-"
        )
        reg_str = f"{s['regression_rate_pct']:.1f}% ({s['regression_runs']}/{s['runs']} · {s['total_regressions']} P2P)"
        lint_str = f"{s['lint_clean_rate_pct']:.1f}% ({s['total_lint_warnings']}w)"
        vto_n = int(s.get("verified_patch_on_timeout_runs", 0))
        vto_sub = f'<div class="cell-sub">(+{vto_n} verified on timeout)</div>' if vto_n > 0 else ""
        p1_rows.append(
            f"<tr>"
            f"<td>{cfg_cell}</td>"
            f"<td><strong>{s['pass_rate_pct']}%</strong> ({s['resolved']}/{s['runs']}){vto_sub}</td>"
            f"<td>{html.escape(f2p_str, quote=True)}</td>"
            f"<td>{html.escape(reg_str, quote=True)}</td>"
            f"<td>{s['avg_churn']:.2f}x<div class=\"cell-sub\">+{s['avg_lines_added']:.1f} / -{s['avg_lines_deleted']:.1f}</div></td>"
            f"<td>{html.escape(lint_str, quote=True)}</td>"
            f"<td>{s['total_dep_hallucinations']}</td>"
            f"</tr>"
        )

        # Pillar 2.2: Cost & Token Efficiency
        cprt_str = f"${s['cprt_usd']:.4f}" if s["cprt_usd"] is not None else "N/A"
        if s["cprt_usd"] is not None and not s["cprt_eligible"]:
            cprt_str += " (est.)"
        if s["effective_tokens_per_pass"] is not None:
            eff_n = int(s["effective_tokens_per_pass"])
            eff_est = " (est.)" if not s["cprt_eligible"] else ""
            eff_html = f'<span title="{eff_n:,} tokens">{html.escape(_format_compact_tokens(eff_n) + eff_est, quote=True)}</span>'
        else:
            eff_html = "N/A"
        avg_in = int(s["avg_prompt_tokens"])
        avg_out = int(s["avg_completion_tokens"])
        avg_think = int(s.get("avg_thinking_tokens", 0))
        avg_uncached = int(s["avg_uncached_input_tokens"])
        think_sub = (
            f'<div class="cell-sub" title="{avg_think:,} thinking tokens">'
            f"(think {html.escape(_format_compact_tokens(avg_think), quote=True)})</div>"
            if avg_think > 0
            else ""
        )
        tok_io_html = (
            f'<span title="{avg_in:,} tokens">{html.escape(_format_compact_tokens(avg_in), quote=True)}</span> / '
            f'<span title="{avg_out:,} tokens">{html.escape(_format_compact_tokens(avg_out), quote=True)}</span>'
            f"{think_sub}"
        )
        ratio_str = f"{s['token_in_out_ratio']:.1f}:1" if s["token_in_out_ratio"] is not None else "N/A"
        cache_html = (
            f"{s['avg_cache_hit_pct']:.1f}%"
            f'<div class="cell-sub"><span title="{avg_uncached:,} tokens">'
            f"{html.escape(_format_compact_tokens(avg_uncached), quote=True)}</span> uncached</div>"
        )
        prov_str = html.escape(
            f"{', '.join(s['telemetry_sources'])} / {', '.join(s['cost_sources'])}",
            quote=True,
        )
        cw_unmeasured_n = int(s.get("cache_write_unmeasured_runs", 0))
        cw_est_total = int(s.get("total_estimated_cache_write_tokens", 0))
        cw_warn_text = (
            f"⚠ CW unmeasured (≥{_format_compact_tokens(cw_est_total)})"
            if cw_est_total > 0
            else "⚠ CW unmeasured"
        )
        cw_sub = (
            f'<div class="cell-sub" style="color:#fbbf24;">{html.escape(cw_warn_text, quote=True)}</div>'
            if cw_unmeasured_n > 0
            else ""
        )
        p2_rows.append(
            f"<tr>"
            f"<td>{cfg_cell}</td>"
            f"<td><strong>{html.escape(cprt_str, quote=True)}</strong><div class=\"cell-sub\">total ${s['total_cost_usd']:.4f}</div></td>"
            f"<td>${s['avg_cost_usd']:.4f}</td>"
            f"<td>{eff_html}</td>"
            f"<td>{tok_io_html}</td>"
            f"<td>{html.escape(ratio_str, quote=True)}</td>"
            f"<td>{cache_html}</td>"
            f"<td><code>{prov_str}</code>{cw_sub}</td>"
            f"</tr>"
        )

        # Pillar 2.3: Agentic Trajectory & Navigation
        ctx_str = (
            f"{_format_compact_tokens(s['avg_turn1_prompt_tokens'])} / "
            f"{_format_compact_tokens(s['avg_peak_prompt_tokens'])}"
            if s.get("has_context_metrics")
            else "-"
        )
        mix_str = (
            f"{s['avg_tool_reads']:.1f}/{s['avg_tool_edits']:.1f}/{s['avg_tool_bash']:.1f}"
            if s.get("has_tool_mix_metrics")
            else "-"
        )
        p3_rows.append(
            f"<tr>"
            f"<td>{cfg_cell}</td>"
            f"<td>{s['avg_turns']:.1f}</td>"
            f"<td>{s['avg_files_inspected']:.1f} / {s['avg_files_edited']:.1f}</td>"
            f"<td>{s['avg_precision']:.2f}</td>"
            f"<td>{s['total_patch_failures']}</td>"
            f"<td>{s['avg_self_correction']:.2f}</td>"
            f"<td>{s['total_hook_denials']}</td>"
            f"<td>{html.escape(ctx_str, quote=True)}</td>"
            f"<td>{html.escape(mix_str, quote=True)}</td>"
            f"<td>{_render_failure_bars_html(s['failure_counts'], s['runs'])}</td>"
            f"</tr>"
        )

        # Pillar 2.4: Latency & Wall-Clock Speed
        res_mean = f"{s['resolved_avg_latency_sec']:.1f}s" if s["has_resolved_scores"] else "N/A"
        p4_rows.append(
            f"<tr>"
            f"<td>{cfg_cell}</td>"
            f"<td><strong>{s['p50_latency_sec']:.1f}s</strong></td>"
            f"<td>{s['p95_latency_sec']:.1f}s</td>"
            f"<td>{html.escape(res_mean, quote=True)}</td>"
            f"<td>{s['avg_latency_sec']:.1f}s</td>"
            f"<td>{s['timed_out_runs']} ({s['timeout_rate_pct']:.1f}%)</td>"
            f"<td>{_render_latency_strip_html(s, scale_max)}</td>"
            f"</tr>"
        )

    return f"""
    <section id="tier-2" class="tier-section">
      <h2>2. Four-Pillar Breakdown</h2>
      <div class="card">
        <h3>2.1 Outcome &amp; Code Quality</h3>
        <table>
          <thead>
            <tr>
              <th>Configuration</th>
              <th>Pass@1</th>
              <th>F2P Pass Rate</th>
              <th>Patch Regression Rate</th>
              <th>Diff Churn (Src)</th>
              <th>Lint Clean</th>
              <th>Dep Halluc.</th>
            </tr>
          </thead>
          <tbody>{"".join(p1_rows)}</tbody>
        </table>
        <p class="footnote">Note: <code>Lint Clean</code> measures scorable runs with <code>new_linter_warnings == 0</code>; <code>new_linter_warnings</code> defaults to <code>0</code> when <code>--lint-cmd</code> is not configured.</p>
      </div>
      <div class="card">
        <h3>2.2 Cost &amp; Token Efficiency</h3>
        <table>
          <thead>
            <tr>
              <th>Configuration</th>
              <th>CPRT ($/Pass)</th>
              <th>Avg Cost / Run</th>
              <th>Effective Tokens / Pass (All Attempts)</th>
              <th>Avg Tokens (In / Out)</th>
              <th>In / Out Ratio</th>
              <th>Cache Hit</th>
              <th>Source</th>
            </tr>
          </thead>
          <tbody>{"".join(p2_rows)}</tbody>
        </table>
      </div>
      <div class="card">
        <h3>2.3 Agentic Trajectory &amp; Navigation</h3>
        <table>
          <thead>
            <tr>
              <th>Configuration</th>
              <th>Avg Turns</th>
              <th>Files (Insp / Edit)</th>
              <th>File Precision</th>
              <th>Patch Apply Fails</th>
              <th>Error Self-Correction</th>
              <th>Hook Denials</th>
              <th>Context (T1 / Peak)</th>
              <th>Tool Mix (R/E/B)</th>
              <th>Failure Modes (9-State)</th>
            </tr>
          </thead>
          <tbody>{"".join(p3_rows)}</tbody>
        </table>
      </div>
      <div class="card">
        <h3>2.4 Latency &amp; Wall-Clock Speed</h3>
        <p class="strip-legend">Scale: 0.0s – {scale_max:.1f}s max observed · <span class="lg-dot lg-p50"></span>P50 · <span class="lg-dot lg-mean"></span>Mean · <span class="lg-dot lg-p95"></span>P95</p>
        <table>
          <thead>
            <tr>
              <th>Configuration</th>
              <th>Median (P50)</th>
              <th>P95</th>
              <th>Resolved Mean</th>
              <th>All-Runs Mean</th>
              <th>Timeouts</th>
              <th>Spread (Min · P50 · Mean · P95 · Max)</th>
            </tr>
          </thead>
          <tbody>{"".join(p4_rows)}</tbody>
        </table>
      </div>
    </section>
"""


def _render_cross_axis_and_strat_html(
    records: list[BenchmarkRunRecord],
    summaries: list[dict[str, Any]],
    task_catalog: dict[str, dict[str, str]] | None = None,
) -> str:
    by_tool: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_canonical: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in summaries:
        by_tool[s["tool"]].append(s)
        by_canonical[s["canonical_model"]].append(s)

    axis1_blocks: list[str] = []
    for tool, tool_runs in sorted(by_tool.items()):
        rows: list[str] = []
        for tr in tool_runs:
            cprt_str = f"${tr['cprt_usd']:.4f}" if tr["cprt_usd"] is not None else "N/A"
            if tr["cprt_usd"] is not None and not tr["cprt_eligible"]:
                cprt_str += " (est.)"
            if tr["effective_tokens_per_pass"] is not None:
                eff_n = int(tr["effective_tokens_per_pass"])
                eff_est = " (est.)" if not tr["cprt_eligible"] else ""
                eff_html = (
                    f'<span title="{eff_n:,} tokens">'
                    f"{html.escape(_format_compact_tokens(eff_n) + eff_est, quote=True)}</span>"
                )
            else:
                eff_html = "N/A"
            disp = html.escape(_display_name_for_summary(tr), quote=True)
            rows.append(
                f"<tr>"
                f"<td><code>{disp}</code></td>"
                f"<td><strong>{tr['composite_score']}</strong></td>"
                f"<td><strong>{tr['quality_score']}</strong></td>"
                f"<td>{tr['pass_rate_pct']}%</td>"
                f"<td>{tr['p50_latency_sec']:.1f}s / {tr['p95_latency_sec']:.1f}s</td>"
                f"<td>{tr['avg_turns']:.1f}</td>"
                f"<td>{html.escape(cprt_str, quote=True)}</td>"
                f"<td>{eff_html}</td>"
                f"<td>{tr['avg_churn']:.2f}x</td>"
                f"</tr>"
            )
        axis1_blocks.append(
            f'<div class="axis-group">'
            f"<h4>Tool Harness: <code>{html.escape(tool, quote=True)}</code></h4>"
            f"<table><thead><tr>"
            f"<th>Config / Model</th><th>Angle 1</th><th>Angle 2</th><th>Pass@1</th>"
            f"<th>P50 / P95</th><th>Avg Turns</th><th>CPRT ($/Pass)</th><th>Eff. Tokens / Pass</th><th>Churn</th>"
            f"</tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
        )

    axis2_blocks: list[str] = []
    for canon_model, model_runs in sorted(by_canonical.items()):
        rows = []
        for mr in model_runs:
            cprt_str = f"${mr['cprt_usd']:.4f}" if mr["cprt_usd"] is not None else "N/A"
            if mr["cprt_usd"] is not None and not mr["cprt_eligible"]:
                cprt_str += " (est.)"
            disp = html.escape(_display_name_for_summary(mr), quote=True)
            rows.append(
                f"<tr>"
                f'<td><span class="pill tool">{html.escape(mr["tool"], quote=True)}</span></td>'
                f"<td><code>{disp}</code></td>"
                f"<td>{mr['pass_rate_pct']}%</td>"
                f"<td>{mr['p50_latency_sec']:.1f}s</td>"
                f"<td>{mr['avg_turns']:.1f}</td>"
                f"<td>{mr['avg_precision']:.2f}</td>"
                f"<td>{mr['avg_cache_hit_pct']:.1f}%</td>"
                f"<td>{html.escape(cprt_str, quote=True)}</td>"
                f"<td>{mr['avg_churn']:.2f}x</td>"
                f"</tr>"
            )
        axis2_blocks.append(
            f'<div class="axis-group">'
            f"<h4>Foundation Model: <code>{html.escape(canon_model, quote=True)}</code></h4>"
            f"<table><thead><tr>"
            f"<th>Tool Harness</th><th>Config / Model</th><th>Pass@1</th><th>P50 Lat</th>"
            f"<th>Avg Turns</th><th>File Precision</th><th>Cache Hit %</th><th>CPRT ($/Pass)</th><th>Churn</th>"
            f"</tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
        )

    strat = _compute_stratified_breakdowns([r for r in records if _is_scorable(r)], task_catalog=task_catalog)
    strat_panels: list[str] = []
    for dim_key, dim_title in (
        ("difficulty", "By Difficulty"),
        ("category", "By Category"),
        ("language", "By Language"),
    ):
        buckets, counts = strat[dim_key]
        if not buckets:
            continue
        th_cells = "".join(f"<th>{html.escape(b, quote=True)}</th>" for b in buckets)
        tr_rows: list[str] = []
        for s in summaries:
            cid = s["config_id"]
            disp = html.escape(_display_name_for_summary(s), quote=True)
            td_cells = []
            for b in buckets:
                res_n, tot_n = counts.get((cid, b), (0, 0))
                if tot_n == 0:
                    td_cells.append("<td>-</td>")
                else:
                    pct = round((res_n / float(tot_n)) * 100.0, 1)
                    td_cells.append(f"<td>{pct}% ({res_n}/{tot_n})</td>")
            tr_rows.append(
                f"<tr><td><code>{disp}</code> <span class=\"pill tool\">{html.escape(s['tool'], quote=True)}</span></td>{''.join(td_cells)}</tr>"
            )
        strat_panels.append(
            f'<div class="strat-panel">'
            f"<h4>{html.escape(dim_title, quote=True)}</h4>"
            f"<table><thead><tr><th>Config</th>{th_cells}</tr></thead><tbody>{''.join(tr_rows)}</tbody></table>"
            f"</div>"
        )

    axis1_inner = "".join(axis1_blocks) if axis1_blocks else '<p class="muted">No scorable configurations available.</p>'
    axis2_inner = "".join(axis2_blocks) if axis2_blocks else '<p class="muted">No scorable configurations available.</p>'
    strat_inner = (
        f'<div class="strat-grid">{"".join(strat_panels)}</div>'
        if strat_panels
        else '<p class="muted">No scorable runs available for stratification.</p>'
    )

    return f"""
    <section id="tier-3" class="tier-section">
      <h2>3. Cross-Axis Comparisons &amp; Stratified Slices</h2>
      <div class="card">
        <h3>3.1 Axis 1: Model-vs-Model (Same Tool)</h3>
        {axis1_inner}
      </div>
      <div class="card">
        <h3>3.2 Axis 2: Cross-Tool (Same Model)</h3>
        {axis2_inner}
      </div>
      <div class="card">
        <h3>3.3 Stratified Breakdown (Category, Difficulty &amp; Language)</h3>
        {strat_inner}
      </div>
    </section>
"""


def _render_appendix_details_html(
    records: list[BenchmarkRunRecord],
    summaries: list[dict[str, Any]],
    palette: list[str],
    task_catalog: dict[str, dict[str, str]] | None = None,
) -> str:
    # 4.2 Per-Task Latency & Token Footprint (collapsed <details>)
    tasks_order: list[str] = []
    seen_tasks: set[str] = set()
    by_task_cfg: dict[tuple[str, str], list[BenchmarkRunRecord]] = defaultdict(list)
    for r in records:
        if r.meta.task not in seen_tasks:
            seen_tasks.add(r.meta.task)
            tasks_order.append(r.meta.task)
        cid = r.meta.config_id or f"{r.meta.tool}:{r.meta.model}"
        by_task_cfg[(r.meta.task, cid)].append(r)

    max_task_lat = max((r.economics.wall_clock_seconds for r in records), default=1.0)
    task_chart_rows: list[str] = []
    for tid in tasks_order:
        tm = _get_task_meta(tid, task_catalog=task_catalog)
        diff_slug = re.sub(r"[^a-z0-9_-]+", "-", tm["difficulty"].lower()).strip("-") or "standard"
        t_bars: list[str] = []
        for idx, s in enumerate(summaries):
            disp_name = _display_name_for_summary(s)
            color = palette[idx % len(palette)]
            t_recs = by_task_cfg.get((tid, s["config_id"]))
            if not t_recs:
                continue
            if len(t_recs) == 1:
                rec = t_recs[0]
                pct_w = max(
                    3.0, min(100.0, (rec.economics.wall_clock_seconds / max(1.0, max_task_lat)) * 100.0)
                )
                status_icon = "✅" if rec.correctness.pass_at_1 else "❌"
                timeout_mark = " ⏱️" if rec.economics.timed_out else ""
                tok_total = rec.economics.prompt_tokens + rec.economics.completion_tokens
                val_html = (
                    f"{status_icon} <strong>{rec.economics.wall_clock_seconds:.1f}s{timeout_mark}</strong> · "
                    f"{tok_total:,} tok · {rec.hygiene.diff_churn_score:.2f}x"
                )
            else:
                n_t = len(t_recs)
                c_t = sum(1 for r in t_recs if r.correctness.pass_at_1)
                mean_lat = sum(r.economics.wall_clock_seconds for r in t_recs) / float(n_t)
                mean_tok = int(
                    round(sum(r.economics.prompt_tokens + r.economics.completion_tokens for r in t_recs) / float(n_t))
                )
                mean_churn = sum(r.hygiene.diff_churn_score for r in t_recs) / float(n_t)
                pct_w = max(3.0, min(100.0, (mean_lat / max(1.0, max_task_lat)) * 100.0))
                status_icon = "✅" if c_t == n_t else ("⚠️" if c_t > 0 else "❌")
                val_html = (
                    f"{status_icon} {c_t}/{n_t} · <strong>{mean_lat:.1f}s</strong> · "
                    f"{mean_tok:,} tok · {mean_churn:.2f}x"
                )
            t_bars.append(
                f'<div class="dim-bar-row">'
                f'  <span class="dim-model-name"><code>{html.escape(disp_name, quote=True)}</code></span>'
                f'  <div class="dim-track">'
                f'    <div class="dim-fill" style="width:{pct_w:.1f}%; background:{color};"></div>'
                f'  </div>'
                f'  <span class="dim-val">{val_html}</span>'
                f"</div>"
            )
        task_chart_rows.append(
            f'<div class="dim-group">'
            f'  <div class="dim-header">'
            f'    <div>{_render_task_hover_badge(tid, task_catalog=task_catalog)} <span class="task-inline-title">— {html.escape(tm["title"], quote=True)}</span></div>'
            f'    <span class="tt-diff diff-{diff_slug}">{html.escape(tm["difficulty"], quote=True)}</span>'
            f"  </div>"
            f'  {"".join(t_bars)}'
            f"</div>"
        )
    chart_body = (
        "".join(task_chart_rows)
        if task_chart_rows
        else '<p class="muted">No per-task runs recorded.</p>'
    )

    # 4.3 Benchmark Task Catalog (collapsed <details>)
    catalog_rows: list[str] = []
    for tid in tasks_order:
        tm = _get_task_meta(tid, task_catalog=task_catalog)
        diff_slug = re.sub(r"[^a-z0-9_-]+", "-", tm["difficulty"].lower()).strip("-") or "standard"
        catalog_rows.append(
            f"<tr>"
            f"<td><code>{html.escape(tid, quote=True)}</code></td>"
            f"<td><code>{html.escape(tm['category'], quote=True)}</code></td>"
            f'<td><span class="tt-diff diff-{diff_slug}">{html.escape(tm["difficulty"], quote=True)}</span></td>'
            f"<td><code>{html.escape(tm['language'], quote=True)}</code></td>"
            f"<td><strong>{html.escape(tm['title'], quote=True)}</strong> — {html.escape(tm['summary'], quote=True)}</td>"
            f"<td><code>{html.escape(tm['files'], quote=True)}</code></td>"
            f"<td>{html.escape(tm['criteria'], quote=True)}</td>"
            f"</tr>"
        )

    # 4.4 Metric Formulas & Field Mapping (collapsed <details>)
    formula_rows: list[str] = []
    for metric, fields_str, formula in _METRIC_FORMULA_ROWS:
        formula_rows.append(
            f"<tr>"
            f"<td><strong>{html.escape(metric, quote=True)}</strong></td>"
            f"<td><code>{html.escape(fields_str, quote=True)}</code></td>"
            f"<td>{html.escape(formula, quote=True)}</td>"
            f"</tr>"
        )

    return f"""
      <details class="appendix-details">
        <summary>4.2 Per-Task Latency &amp; Token Footprint ({len(tasks_order)} Task(s))</summary>
        <div class="appendix-body">{chart_body}</div>
      </details>
      <details class="appendix-details">
        <summary>4.3 Benchmark Task Catalog ({len(tasks_order)} Task(s))</summary>
        <div class="appendix-body">
          <table>
            <thead>
              <tr>
                <th>Task ID</th>
                <th>Category</th>
                <th>Difficulty</th>
                <th>Language</th>
                <th>Title &amp; Summary</th>
                <th>Target Files</th>
                <th>Acceptance Criteria</th>
              </tr>
            </thead>
            <tbody>{"".join(catalog_rows)}</tbody>
          </table>
        </div>
      </details>
      <details class="appendix-details">
        <summary>4.4 Metric Formulas &amp; Field Mapping</summary>
        <div class="appendix-body">
          <table>
            <thead>
              <tr>
                <th>Metric</th>
                <th><code>results.jsonl</code> Source Field(s)</th>
                <th>Formula &amp; Edge-Case Rules</th>
              </tr>
            </thead>
            <tbody>{"".join(formula_rows)}</tbody>
          </table>
          <p class="footnote">Runs with <code>failure_reason == "verification_error"</code> are excluded from Tiers 1–3 scoring and retained in 4.1 Per-Task Run Matrix. <code>new_linter_warnings</code> defaults to <code>0</code> when <code>--lint-cmd</code> is omitted. Latency percentiles use R-7 linear interpolation (<code>pos = (q / 100) * (n - 1)</code>).</p>
        </div>
      </details>
"""


def _build_html_report(
    records: list[BenchmarkRunRecord],
    summaries: list[dict[str, Any]],
    task_catalog: dict[str, dict[str, str]] | None = None,
) -> str:
    ordered = _sorted_summaries_by_angle1(summaries)
    resolved_summaries = [s for s in ordered if s["resolved"] > 0]
    winner_a1 = (
        min(
            resolved_summaries,
            key=lambda s: (
                -s.get("composite_score", 0.0),
                -s["pass_rate_pct"],
                s["avg_latency_sec"],
                s["config_id"],
            ),
        )
        if resolved_summaries
        else None
    )
    winner_a2 = (
        min(
            resolved_summaries,
            key=lambda s: (
                -s.get("quality_score", 0.0),
                -s["pass_rate_pct"],
                s["avg_latency_sec"],
                s["config_id"],
            ),
        )
        if resolved_summaries
        else None
    )
    has_repeats = any(s.get("repeats_observed", 1) > 1 for s in ordered)
    scope_meta = _compute_run_scope_meta(records, summaries, task_catalog=task_catalog)

    def _color_for(idx: int) -> str:
        return _FALLBACK_PALETTE[idx % len(_FALLBACK_PALETTE)]

    # Header scope metadata strip
    meta_chips = [
        f"<span><strong>Scope:</strong> {html.escape(scope_meta['scope_text'], quote=True)}</span>",
        f"<span><strong>Distinct Configurations:</strong> {len(summaries)}</span>",
    ]
    if scope_meta["languages"]:
        meta_chips.append(
            f"<span><strong>Languages:</strong> {html.escape(', '.join(scope_meta['languages']), quote=True)}</span>"
        )
    meta_chips.append(f"<span><strong>Timeouts:</strong> {scope_meta['total_timed_out']} Timeout(s)</span>")

    exclusion_note_html = _exclusion_note(records)
    exclusion_html = (
        f'<div class="exclusion-banner">⚠️ {html.escape(exclusion_note_html, quote=True)}</div>'
        if exclusion_note_html
        else ""
    )

    # Tier 1: Dual-Angle Winner Summary Cards (or neutral zero-resolved banner)
    if ordered:
        if winner_a1 and winner_a2:
            w1_disp = html.escape(_display_name_for_summary(winner_a1), quote=True)
            w2_disp = html.escape(_display_name_for_summary(winner_a2), quote=True)
            w1_cprt = (
                f"${winner_a1['cprt_usd']:.4f}" + (" (est.)" if not winner_a1["cprt_eligible"] else "")
                if winner_a1["cprt_usd"] is not None
                else "N/A"
            )
            w2_reg = winner_a2["total_regressions"]
            w2_reg_label = f"{w2_reg} regression{'' if w2_reg == 1 else 's'}"
            dual_angle_html = f"""
      <div class="angle-callout-grid">
        <div class="angle-box angle-box-1">
          <div class="angle-tag">⚡ ANGLE 1 · INTERACTIVE PAIR-PROGRAMMING</div>
          <div class="angle-title">Engineering &amp; Speed Winner: <code>{w1_disp}</code> ({winner_a1['composite_score']}/100)</div>
          <div class="angle-desc">
            Pass@1 <strong>{winner_a1['pass_rate_pct']}% ({winner_a1['resolved']}/{winner_a1['runs']})</strong> ·
            P50 / P95 <strong>{winner_a1['p50_latency_sec']:.1f}s / {winner_a1['p95_latency_sec']:.1f}s</strong> ·
            CPRT <strong>{html.escape(w1_cprt, quote=True)}</strong> ·
            Cache Hit <strong>{winner_a1['avg_cache_hit_pct']:.1f}%</strong>
          </div>
        </div>
        <div class="angle-box angle-box-2">
          <div class="angle-tag">💎 ANGLE 2 · AUTONOMOUS / BACKGROUND PRs</div>
          <div class="angle-title">Pure Accuracy + Code Quality Winner: <code>{w2_disp}</code> ({winner_a2['quality_score']}/100)</div>
          <div class="angle-desc">
            Pass@1 <strong>{winner_a2['pass_rate_pct']}% ({winner_a2['resolved']}/{winner_a2['runs']})</strong> ·
            <strong>{winner_a2['regression_rate_pct']:.1f}%</strong> reg rate (<strong>{w2_reg_label}</strong>) ·
            Resolved Churn <strong>{winner_a2['resolved_avg_churn']:.2f}x</strong> ·
            Lint Clean <strong>{winner_a2['lint_clean_rate_pct']:.1f}%</strong>
          </div>
        </div>
      </div>
"""
        else:
            dual_angle_html = """
      <div class="angle-box neutral-banner">
        <div class="angle-tag">⚠️ NO RESOLVED CONFIGURATIONS</div>
        <div class="angle-title">No configuration resolved any task</div>
        <div class="angle-desc">Cohort-relative sub-scores, CPRT, Effective Tokens / Pass, and Resolved Mean latency are marked <strong>N/A</strong> until at least one run resolves.</div>
      </div>
"""
    else:
        dual_angle_html = """
      <div class="angle-box neutral-banner">
        <div class="angle-tag">ℹ️ NO SCORABLE CONFIGURATIONS</div>
        <div class="angle-title">No scorable configurations available</div>
        <div class="angle-desc">Inspect Tier 4.1 below for any recorded or excluded environment-error runs.</div>
      </div>
"""

    # Tier 1.1: Compact 8-column sortable #exec-table
    min_cprt = min(
        (s["cprt_usd"] for s in ordered if s["cprt_usd"] is not None and s["cprt_eligible"]),
        default=None,
    )
    exec_rows_html: list[str] = []
    for idx, s in enumerate(ordered):
        color = _color_for(idx)
        is_a1_win = winner_a1 is not None and s["config_id"] == winner_a1["config_id"]
        is_a2_win = winner_a2 is not None and s["config_id"] == winner_a2["config_id"]
        badges: list[str] = []
        if is_a1_win:
            badges.append('<span class="winner-pill">🏆 #1 Speed &amp; Eng</span>')
        if is_a2_win:
            badges.append('<span class="quality-pill">💎 #1 Pure Accuracy &amp; Quality</span>')
        if (
            min_cprt is not None
            and s["cprt_usd"] is not None
            and s["cprt_eligible"]
            and abs(s["cprt_usd"] - min_cprt) < 1e-9
        ):
            badges.append(
                f'<span class="contender-pill">💰 Lowest CPRT (${s["cprt_usd"]:.4f}/Pass)</span>'
            )
        if not badges:
            badges.append('<span class="contender-pill">⚖️ Contender</span>')
        if s.get("pareto_optimal"):
            badges.append('<span class="pareto-pill">⭐ Pareto</span>')
        if s.get("timed_out_runs", 0) > 0:
            badges.append(
                f'<span class="timeout-pill">⏱️ {s["timed_out_runs"]}/{s["runs"]} Timed Out</span>'
            )

        disp = html.escape(_display_name_for_summary(s), quote=True)
        tool_esc = html.escape(s["tool"], quote=True)
        cfg_attr = html.escape(s["config_id"], quote=True)
        pass_sub = (
            f'<div class="cell-sub">p@k {s["pass_at_k_pct"]}% / p^k {s["pass_pow_k_pct"]}%</div>'
            if has_repeats
            else ""
        )
        pass_html = (
            f"<strong>{s['pass_rate_pct']}%</strong> ({s['resolved']}/{s['runs']}) "
            f"<small>[{s['pass_ci95_low_pct']}–{s['pass_ci95_high_pct']}%]</small>{pass_sub}"
        )
        cprt_str = f"${s['cprt_usd']:.4f}" if s["cprt_usd"] is not None else "N/A"
        if s["cprt_usd"] is not None and not s["cprt_eligible"]:
            cprt_str += " (est.)"
        lat_mean_str = html.escape(
            _format_latency_with_timeouts(s["avg_latency_sec"], s.get("timed_out_runs", 0)),
            quote=True,
        )
        fail_compact = html.escape(_format_compact_failure_summary(s["failure_counts"]), quote=True)
        exec_rows_html.append(
            f'<tr data-a1="{s["composite_score"]}" data-a2="{s["quality_score"]}" '
            f'data-pass="{s["pass_rate_pct"]}" data-lat="{s["avg_latency_sec"]}" data-cfg="{cfg_attr}">'
            f'<td><div class="cfg-name"><span class="cfg-dot" style="background:{color};"></span>'
            f'<code>{disp}</code> <span class="pill tool">{tool_esc}</span></div>'
            f'<div class="badge-row">{"".join(badges)}</div></td>'
            f'<td><strong>⚡ {s["composite_score"]}</strong> <span class="muted">/</span> '
            f'<strong style="color:#c084fc;">💎 {s["quality_score"]}</strong></td>'
            f"<td>{pass_html}</td>"
            f'<td><strong>{html.escape(cprt_str, quote=True)}</strong>'
            f'<div class="cell-sub">${s["avg_cost_usd"]:.4f} avg/run</div></td>'
            f'<td><strong>{s["p50_latency_sec"]:.1f}s</strong> / {s["p95_latency_sec"]:.1f}s'
            f'<div class="cell-sub">mean {lat_mean_str}</div></td>'
            f"<td>{s['avg_cache_hit_pct']:.1f}%</td>"
            f"<td>{s['avg_churn']:.2f}x · {s['regression_rate_pct']:.1f}%</td>"
            f"<td><code>{fail_compact}</code></td>"
            f"</tr>"
        )

    # Hero Visuals: Left = Pareto SVG, Right = 6-Dimension Normalized Sub-Score Bars
    pareto_svg = _render_pareto_svg(ordered, _FALLBACK_PALETTE)
    dim_rows_html: list[str] = []
    if ordered:
        def _fmt_churn(s: dict[str, Any]) -> str:
            return f"{s['resolved_avg_churn']:.2f}x churn ({s['churn_score']:.0f}%)" if s["has_resolved_scores"] else "N/A"

        def _fmt_hyg(s: dict[str, Any]) -> str:
            return (
                f"{s['hygiene_clean_score']:.0f}% ({s['total_regressions']} P2P · {s['total_lint_warnings']}w)"
                if s["has_resolved_scores"]
                else "N/A"
            )

        def _fmt_spd(s: dict[str, Any]) -> str:
            return f"{s['resolved_avg_latency_sec']:.1f}s avg ({s['speed_score']:.0f}%)" if s["has_resolved_scores"] else "N/A"

        def _fmt_prec(s: dict[str, Any]) -> str:
            return f"{s['resolved_avg_precision']:.2f} precision ({s['prec_score']:.0f}%)" if s["has_resolved_scores"] else "N/A"

        def _fmt_tok(s: dict[str, Any]) -> str:
            if not s["has_resolved_scores"]:
                return "N/A"
            if not s["tok_eligible"]:
                return f"N/A (est.) ({_format_compact_tokens(s['resolved_avg_total_tokens'])} tok)"
            return f"{_format_compact_tokens(s['resolved_avg_total_tokens'])} tok ({s['tok_score']:.0f}%)"

        dimensions = [
            ("Pass@1 Accuracy (A1: 45% | A2: 65%)", "pass_rate_pct", lambda s: f"{s['pass_rate_pct']}% ({s['resolved']}/{s['runs']})"),
            ("Diff Surgicality / 1.0x Churn (A1: 10% | A2: 25%)", "churn_score", _fmt_churn),
            ("Zero-Regression & Lint Hygiene (A2: 10%)", "hygiene_clean_score", _fmt_hyg),
            ("Execution Speed (A1: 20%)", "speed_score", _fmt_spd),
            ("File Navigation Precision (A1: 15%)", "prec_score", _fmt_prec),
            ("Token Efficiency (A1: 10%)", "tok_score", _fmt_tok),
        ]
        for dim_label, score_key, fmt_fn in dimensions:
            best_val = max(s.get(score_key, 0.0) for s in ordered)
            if best_val <= 0.0:
                win_tag = '<span class="dim-tie">N/A</span>'
            else:
                best_models = [
                    html.escape(_display_name_for_summary(s), quote=True)
                    for s in ordered
                    if abs(s.get(score_key, 0.0) - best_val) < 0.05
                ]
                win_tag = (
                    f'<span class="dim-tie">🤝 TIE ({", ".join(best_models)})</span>'
                    if len(best_models) > 1
                    else f'<span class="dim-win">🏆 Winner: {best_models[0]}</span>'
                )
            bars_inner: list[str] = []
            for idx, s in enumerate(ordered):
                color = _color_for(idx)
                val = max(2.0, float(s.get(score_key, 0.0)))
                val_title = (
                    f' title="{int(s["resolved_avg_total_tokens"]):,} tokens"'
                    if score_key == "tok_score" and s["has_resolved_scores"]
                    else ""
                )
                bars_inner.append(
                    f'<div class="dim-bar-row">'
                    f'  <span class="dim-model-name"><code>{html.escape(_display_name_for_summary(s), quote=True)}</code></span>'
                    f'  <div class="dim-track">'
                    f'    <div class="dim-fill" style="width:{val}%; background:{color};"></div>'
                    f"  </div>"
                    f'  <span class="dim-val"{val_title}>{html.escape(fmt_fn(s), quote=True)}</span>'
                    f"</div>"
                )
            dim_rows_html.append(
                f'<div class="dim-group">'
                f'  <div class="dim-header"><span>{html.escape(dim_label, quote=True)}</span>{win_tag}</div>'
                f'  {"".join(bars_inner)}'
                f"</div>"
            )
    else:
        dim_rows_html.append('<p class="pareto-empty">No scorable configurations available.</p>')

    # Tier 2 & Tier 3
    tier2_html = _render_pillar_tables_html(ordered)
    tier3_html = _render_cross_axis_and_strat_html(records, ordered, task_catalog=task_catalog)

    # Tier 4.1: Filterable Per-Task Run Matrix + 4.2..4.4 Collapsed Appendices
    cfg_options_map: dict[str, str] = {}
    has_verification_error = False
    run_rows_html: list[str] = []
    for r in records:
        cid = r.meta.config_id or f"{r.meta.tool}:{r.meta.model}"
        if cid not in cfg_options_map:
            cfg_options_map[cid] = r.meta.label or f"{r.meta.tool} / {r.meta.model}"
        if r.correctness.failure_reason == _VERIFICATION_ERROR:
            has_verification_error = True
        status_cls = "pass" if r.correctness.pass_at_1 else "fail"
        status_label = "PASSED" if r.correctness.pass_at_1 else "FAILED"
        timeout_badge = " <span class='status timeout'>⏱️ TIMEOUT</span>" if r.economics.timed_out else ""
        tm = _get_task_meta(r.meta.task, task_catalog=task_catalog)
        cid_attr = html.escape(cid, quote=True)
        reason_attr = html.escape(r.correctness.failure_reason, quote=True)
        tok_in = int(r.economics.prompt_tokens)
        tok_out = int(r.economics.completion_tokens)
        tok_think_n = int(r.economics.thinking_tokens)
        tok_think_sub = (
            f'<div class="cell-sub" title="{tok_think_n:,} thinking tokens">'
            f"(think {html.escape(_format_compact_tokens(tok_think_n), quote=True)})</div>"
            if tok_think_n > 0
            else ""
        )
        tok_cell = (
            f'<span title="{tok_in:,} tokens">{html.escape(_format_compact_tokens(tok_in), quote=True)}</span> / '
            f'<span title="{tok_out:,} tokens">{html.escape(_format_compact_tokens(tok_out), quote=True)}</span>'
            f"{tok_think_sub}"
        )
        run_rows_html.append(
            f'<tr data-cfg="{cid_attr}" data-status="{status_cls}" '
            f'data-timeout="{1 if r.economics.timed_out else 0}" data-reason="{reason_attr}">'
            f"<td>{_render_task_hover_badge(r.meta.task, task_catalog=task_catalog)}"
            f"<div class='task-sub-caption'>{html.escape(tm['title'], quote=True)}</div></td>"
            f'<td><span class="pill tool">{html.escape(r.meta.tool, quote=True)}</span> '
            f"<code>{html.escape(r.meta.model, quote=True)}</code> "
            f'<span class="muted">t{r.meta.trial_index}</span></td>'
            f"<td><span class='status {status_cls}'>{status_label}</span>{timeout_badge}</td>"
            f"<td><code>{html.escape(_failure_label(r), quote=True)}</code></td>"
            f"<td>{html.escape(_f2p_cell(r), quote=True)}</td>"
            f"<td>{r.correctness.regression_delta}</td>"
            f"<td>{r.economics.wall_clock_seconds:.1f}s</td>"
            f"<td>{r.efficiency.total_turns}</td>"
            f"<td>{r.efficiency.files_inspected}/{r.efficiency.files_edited} · {r.efficiency.file_relevance_precision:.2f}</td>"
            f"<td>{tok_cell}</td>"
            f"<td>{round(r.economics.cache_hit_rate * 100.0, 1):.1f}%</td>"
            f"<td><code>{html.escape(r.economics.telemetry_source, quote=True)}</code></td>"
            f"<td>+{r.hygiene.lines_added}/-{r.hygiene.lines_deleted} · {r.hygiene.diff_churn_score:.2f}x</td>"
            f"<td>${r.economics.estimated_cost_usd:.4f}</td>"
            f"</tr>"
        )

    cfg_options_html = ['<option value="" data-all="1">All Configs</option>']
    for cid in sorted(cfg_options_map):
        cfg_options_html.append(
            f'<option value="{html.escape(cid, quote=True)}">{html.escape(cfg_options_map[cid], quote=True)}</option>'
        )
    status_options_html = [
        '<option value="" data-all="1">All Outcomes</option>',
        '<option value="pass">Passed</option>',
        '<option value="fail">Failed</option>',
        '<option value="timeout">Timed Out</option>',
    ]
    if has_verification_error:
        status_options_html.append('<option value="verification_error">Verification Error</option>')

    appendix_html = _render_appendix_details_html(records, ordered, _FALLBACK_PALETTE, task_catalog=task_catalog)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <title>SWE AI Benchmark Report</title>
  <style>
    :root {{
      --bg: #0f172a;
      --card: #1e293b;
      --card-alt: #162032;
      --text: #f8fafc;
      --muted: #94a3b8;
      --accent: #38bdf8;
      --purple: #a855f7;
      --pass: #22c55e;
      --fail: #ef4444;
      --warn: #f59e0b;
      --border: #334155;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      margin: 0;
      padding: 28px;
      line-height: 1.5;
    }}
    .container {{ max-width: 1460px; margin: 0 auto; }}
    h1 {{ margin: 0 0 8px 0; font-size: 26px; }}
    h2 {{ font-size: 20px; color: var(--accent); margin: 0 0 14px 0; }}
    h3 {{ font-size: 15.5px; color: #e2e8f0; margin: 0 0 12px 0; }}
    h4 {{ font-size: 13.5px; color: #cbd5e1; margin: 0 0 10px 0; }}
    .meta-strip {{
      display: flex;
      flex-wrap: wrap;
      gap: 10px 18px;
      color: #cbd5e1;
      font-size: 13px;
      margin-bottom: 14px;
    }}
    .exclusion-banner {{
      background: rgba(245, 158, 11, 0.14);
      border: 1px solid rgba(245, 158, 11, 0.45);
      color: #fcd34d;
      border-radius: 8px;
      padding: 10px 14px;
      font-size: 13px;
      margin-bottom: 14px;
    }}
    .tier-nav {{
      position: sticky;
      top: 0;
      z-index: 200;
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      background: rgba(15, 23, 42, 0.94);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 10px 14px;
      margin-bottom: 20px;
    }}
    .tier-nav a {{
      color: #cbd5e1;
      text-decoration: none;
      font-size: 12.5px;
      font-weight: 700;
      padding: 5px 12px;
      border-radius: 999px;
      background: var(--card);
      border: 1px solid var(--border);
    }}
    .tier-nav a:hover {{ border-color: var(--accent); color: #38bdf8; }}
    .tier-section {{ scroll-margin-top: 64px; margin-bottom: 28px; }}
    .card {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 20px;
      margin-bottom: 18px;
      overflow-x: auto;
    }}
    .card-head-row {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 12px;
      margin-bottom: 12px;
    }}
    .angle-toggle-bar {{ display: flex; gap: 8px; flex-wrap: wrap; }}
    .angle-btn {{
      background: var(--card-alt);
      color: #cbd5e1;
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 7px 13px;
      font-size: 12.5px;
      font-weight: 700;
      cursor: pointer;
    }}
    .angle-btn:hover {{ border-color: var(--accent); color: #fff; }}
    .angle-btn.active {{
      background: rgba(56, 189, 248, 0.18);
      border-color: var(--accent);
      color: #38bdf8;
    }}
    .angle-callout-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(420px, 1fr));
      gap: 14px;
      margin-bottom: 18px;
    }}
    .angle-box {{
      border-radius: 10px;
      padding: 14px 16px;
      border: 1px solid var(--border);
    }}
    .angle-box-1 {{
      background: rgba(56, 189, 248, 0.08);
      border-color: rgba(56, 189, 248, 0.35);
    }}
    .angle-box-2 {{
      background: rgba(168, 85, 247, 0.09);
      border-color: rgba(168, 85, 247, 0.4);
    }}
    .neutral-banner {{
      background: rgba(148, 163, 184, 0.09);
      margin-bottom: 18px;
    }}
    .angle-tag {{ font-size: 11px; font-weight: 800; letter-spacing: 0.5px; color: var(--muted); margin-bottom: 4px; }}
    .angle-title {{ font-size: 15.5px; font-weight: 800; color: #f8fafc; margin-bottom: 5px; }}
    .angle-desc {{ font-size: 12.5px; color: #cbd5e1; }}
    .hero-visuals-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(520px, 1fr));
      gap: 18px;
      margin-bottom: 18px;
    }}
    .chart-panel {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 18px;
      overflow-x: auto;
    }}
    .cfg-name {{ display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }}
    .cfg-dot {{ width: 9px; height: 9px; border-radius: 50%; display: inline-block; flex-shrink: 0; }}
    .badge-row {{ display: flex; flex-wrap: wrap; gap: 5px; margin-top: 5px; }}
    .winner-pill {{
      background: rgba(56, 189, 248, 0.18);
      color: #38bdf8;
      border: 1px solid rgba(56, 189, 248, 0.45);
      padding: 2px 9px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 800;
    }}
    .quality-pill {{
      background: rgba(168, 85, 247, 0.2);
      color: #d8b4fe;
      border: 1px solid rgba(168, 85, 247, 0.45);
      padding: 2px 9px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 800;
    }}
    .contender-pill {{
      background: rgba(34, 197, 94, 0.18);
      color: #4ade80;
      border: 1px solid rgba(34, 197, 94, 0.4);
      padding: 2px 9px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 700;
    }}
    .pareto-pill {{
      background: rgba(250, 204, 21, 0.16);
      color: #fde047;
      border: 1px solid rgba(250, 204, 21, 0.4);
      padding: 2px 9px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 700;
    }}
    .timeout-pill {{
      background: rgba(245, 158, 11, 0.18);
      color: #fbbf24;
      border: 1px solid rgba(245, 158, 11, 0.45);
      padding: 2px 9px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 700;
    }}
    .cell-sub {{ font-size: 11px; color: var(--muted); margin-top: 2px; }}
    .muted {{ color: var(--muted); }}
    .footnote {{ color: var(--muted); font-size: 12px; margin: 10px 0 0 0; }}
    .pareto-empty {{ color: var(--muted); font-size: 13px; margin: 0; }}
    .dim-group {{ padding: 9px 0; border-bottom: 1px solid rgba(255,255,255,0.06); }}
    .dim-group:last-child {{ border-bottom: none; }}
    .dim-header {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-size: 12px;
      font-weight: 600;
      color: #cbd5e1;
      margin-bottom: 6px;
      gap: 8px;
    }}
    .dim-win {{ color: #38bdf8; font-size: 11px; font-weight: 700; }}
    .dim-tie {{ color: #4ade80; font-size: 11px; font-weight: 700; }}
    .dim-bar-row {{
      display: grid;
      grid-template-columns: 150px 1fr 200px;
      align-items: center;
      gap: 10px;
      margin: 4px 0;
      font-size: 12px;
    }}
    .dim-track {{
      width: 100%;
      height: 8px;
      background: rgba(255,255,255,0.08);
      border-radius: 999px;
      overflow: hidden;
    }}
    .dim-fill {{ height: 100%; border-radius: 999px; }}
    .dim-val {{ color: #cbd5e1; font-size: 11.5px; text-align: right; white-space: nowrap; }}
    .fail-bar-wrap {{ min-width: 170px; }}
    .fail-bar {{
      display: flex;
      width: 100%;
      height: 10px;
      border-radius: 999px;
      overflow: hidden;
      background: rgba(255,255,255,0.08);
      margin-bottom: 4px;
    }}
    .fail-seg {{ display: block; height: 100%; }}
    .fail-counts {{ font-size: 11px; color: var(--muted); }}
    .strip-legend {{ font-size: 12px; color: var(--muted); margin: 0 0 10px 0; display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }}
    .lg-dot {{ width: 8px; height: 8px; border-radius: 50%; display: inline-block; }}
    .lg-p50 {{ background: #38bdf8; }}
    .lg-mean {{ background: #f8fafc; }}
    .lg-p95 {{ background: #f59e0b; }}
    .lat-strip {{
      position: relative;
      min-width: 160px;
      height: 14px;
      background: rgba(255,255,255,0.08);
      border-radius: 999px;
    }}
    .lat-span {{
      position: absolute;
      top: 3px;
      height: 8px;
      background: rgba(56, 189, 248, 0.35);
      border-radius: 999px;
    }}
    .lat-mark {{
      position: absolute;
      top: 1px;
      width: 3px;
      height: 12px;
      border-radius: 2px;
    }}
    .lat-p50 {{ background: #38bdf8; }}
    .lat-mean {{ background: #f8fafc; }}
    .lat-p95 {{ background: #f59e0b; }}
    .axis-group {{ margin-bottom: 16px; }}
    .axis-group:last-child {{ margin-bottom: 0; }}
    .strat-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(360px, 1fr));
      gap: 16px;
    }}
    .strat-panel {{
      background: var(--card-alt);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 14px;
      overflow-x: auto;
    }}
    .filter-bar {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 10px;
      margin-bottom: 14px;
    }}
    .filter-bar select {{
      background: var(--card-alt);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 6px 10px;
      font-size: 12.5px;
    }}
    .runs-count {{ color: var(--muted); font-size: 12.5px; margin-left: auto; }}
    .appendix-details {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 12px;
      margin-bottom: 14px;
      overflow: hidden;
    }}
    .appendix-details summary {{
      padding: 14px 18px;
      font-weight: 700;
      font-size: 14.5px;
      color: #e2e8f0;
      cursor: pointer;
      user-select: none;
    }}
    .appendix-details summary:hover {{ color: var(--accent); }}
    .appendix-body {{ padding: 0 18px 18px 18px; overflow-x: auto; }}
    .task-inline-title {{ color: var(--muted); font-weight: 400; font-size: 11.5px; }}
    .task-sub-caption {{ color: var(--muted); font-size: 11.5px; margin-top: 3px; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 12.8px; }}
    th, td {{ padding: 9px 10px; text-align: left; border-bottom: 1px solid var(--border); vertical-align: middle; }}
    th {{ color: var(--muted); font-weight: 600; font-size: 12px; }}
    .pill {{
      background: #0284c7;
      color: white;
      padding: 2px 9px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 600;
    }}
    .status {{
      padding: 3px 9px;
      border-radius: 6px;
      font-size: 11px;
      font-weight: 700;
    }}
    .status.pass {{ background: rgba(34, 197, 94, 0.2); color: var(--pass); }}
    .status.fail {{ background: rgba(239, 68, 68, 0.2); color: var(--fail); }}
    .status.timeout {{ background: rgba(245, 158, 11, 0.2); color: #fbbf24; margin-left: 4px; }}
    code {{ background: rgba(255,255,255,0.08); padding: 2px 6px; border-radius: 4px; font-size: 12px; }}
    .task-hover-wrap {{
      position: relative;
      display: inline-flex;
      align-items: center;
      gap: 5px;
      cursor: help;
    }}
    .task-code {{ border-bottom: 1px dashed rgba(56, 189, 248, 0.6); }}
    .task-hover-wrap:hover .task-code {{ background: rgba(56, 189, 248, 0.2); color: #38bdf8; }}
    .info-dot {{ color: var(--accent); font-size: 12px; opacity: 0.85; }}
    .task-tooltip {{
      visibility: hidden;
      opacity: 0;
      pointer-events: none;
      position: absolute;
      left: 0;
      bottom: calc(100% + 8px);
      width: 380px;
      background: #0b1120;
      border: 1px solid var(--accent);
      border-radius: 10px;
      padding: 12px 14px;
      box-shadow: 0 14px 32px rgba(0, 0, 0, 0.65);
      z-index: 1000;
      font-weight: 400;
      white-space: normal;
    }}
    .task-hover-wrap:hover .task-tooltip {{ visibility: visible; opacity: 1; }}
    .tt-header {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px; }}
    .tt-id {{ font-weight: 800; color: var(--accent); font-size: 12px; }}
    .tt-diff {{
      font-size: 10.5px;
      font-weight: 700;
      padding: 2px 8px;
      border-radius: 999px;
      text-transform: uppercase;
    }}
    .diff-easy {{ background: rgba(34, 197, 94, 0.2); color: #4ade80; }}
    .diff-medium {{ background: rgba(245, 158, 11, 0.2); color: #fbbf24; }}
    .diff-hard {{ background: rgba(239, 68, 68, 0.2); color: #f87171; }}
    .diff-standard {{ background: rgba(148, 163, 184, 0.2); color: #cbd5e1; }}
    .tt-title {{ font-weight: 700; color: #f8fafc; font-size: 13px; margin-bottom: 5px; }}
    .tt-summary {{ color: #cbd5e1; font-size: 12px; margin-bottom: 8px; line-height: 1.45; }}
    .tt-meta {{ color: var(--muted); font-size: 11px; margin-top: 3px; }}
  </style>
</head>
<body>
  <div class="container">
    <h1>🏆 SWE AI Benchmark Report</h1>
    <div class="meta-strip">{"".join(meta_chips)}</div>
    {exclusion_html}
    <nav class="tier-nav" aria-label="Report sections">
      <a href="#tier-1">1. Executive Verdict</a>
      <a href="#tier-2">2. Four-Pillar Breakdown</a>
      <a href="#tier-3">3. Cross-Axis &amp; Stratified</a>
      <a href="#tier-4">4. Run Matrix &amp; Appendix</a>
    </nav>

    <section id="tier-1" class="tier-section">
      <h2>1. Executive Verdict</h2>
      {dual_angle_html}
      <div class="card">
        <div class="card-head-row">
          <h3 style="margin:0;">1.1 Executive Leaderboard</h3>
          <div class="angle-toggle-bar">
            <button type="button" class="angle-btn active" onclick="sortExec('a1', this)">⚡ Angle 1: Speed &amp; Eng</button>
            <button type="button" class="angle-btn" onclick="sortExec('a2', this)">💎 Angle 2: Pure Accuracy &amp; Quality</button>
          </div>
        </div>
        <table id="exec-table">
          <thead>
            <tr>
              <th>Configuration</th>
              <th>Angle 1 / Angle 2</th>
              <th>Pass@1 (95% CI)</th>
              <th>CPRT ($/Pass)</th>
              <th>Latency P50 / P95</th>
              <th>Cache Hit</th>
              <th>Churn · Reg Rate</th>
              <th>Failure Breakdown</th>
            </tr>
          </thead>
          <tbody>{"".join(exec_rows_html)}</tbody>
        </table>
      </div>
      <div class="hero-visuals-grid">
        <div class="chart-panel">
          <h3>📈 Accuracy vs. Cost (CPRT) Pareto Frontier</h3>
          {pareto_svg}
        </div>
        <div class="chart-panel">
          <h3>📊 6-Dimension Normalized Sub-Score Comparison</h3>
          {"".join(dim_rows_html)}
        </div>
      </div>
    </section>

    {tier2_html}
    {tier3_html}

    <section id="tier-4" class="tier-section">
      <h2>4. Granular Details &amp; Appendix</h2>
      <div class="card">
        <h3>4.1 Per-Task Run Matrix</h3>
        <div class="filter-bar">
          <select id="flt-cfg" onchange="filterRuns()" aria-label="Filter by configuration">
            {"".join(cfg_options_html)}
          </select>
          <select id="flt-status" onchange="filterRuns()" aria-label="Filter by outcome">
            {"".join(status_options_html)}
          </select>
          <span id="runs-count" class="runs-count">Showing {len(records)} of {len(records)} runs</span>
        </div>
        <table id="runs-table">
          <thead>
            <tr>
              <th>Task</th>
              <th>Config</th>
              <th>Status</th>
              <th>Failure Reason</th>
              <th>F2P</th>
              <th>Reg</th>
              <th>Latency</th>
              <th>Turns</th>
              <th>Files (I/E) · Prec</th>
              <th>Tokens (In / Out)</th>
              <th>Cache</th>
              <th>Telemetry</th>
              <th>Diff · Churn</th>
              <th>Cost</th>
            </tr>
          </thead>
          <tbody>{"".join(run_rows_html)}</tbody>
        </table>
      </div>
      {appendix_html}
    </section>
  </div>
  <script>
    function sortExec(angleKey, btn) {{
      document.querySelectorAll('.angle-btn').forEach(b => b.classList.remove('active'));
      if (btn) btn.classList.add('active');
      const tbody = document.querySelector('#exec-table tbody');
      if (!tbody) return;
      const rows = Array.from(tbody.querySelectorAll('tr'));
      rows.sort((a, b) => {{
        const primary = parseFloat(b.dataset[angleKey] || '0') - parseFloat(a.dataset[angleKey] || '0');
        if (primary !== 0) return primary;
        const passDiff = parseFloat(b.dataset.pass || '0') - parseFloat(a.dataset.pass || '0');
        if (passDiff !== 0) return passDiff;
        const latDiff = parseFloat(a.dataset.lat || '0') - parseFloat(b.dataset.lat || '0');
        if (latDiff !== 0) return latDiff;
        const ca = a.dataset.cfg || '';
        const cb = b.dataset.cfg || '';
        return ca < cb ? -1 : ca > cb ? 1 : 0;
      }});
      rows.forEach(r => tbody.appendChild(r));
    }}
    function filterRuns() {{
      const cfgSel = document.getElementById('flt-cfg');
      const stSel = document.getElementById('flt-status');
      const tbody = document.querySelector('#runs-table tbody');
      const counter = document.getElementById('runs-count');
      if (!tbody || !cfgSel || !stSel) return;
      const rows = Array.from(tbody.querySelectorAll('tr'));
      let visible = 0;
      rows.forEach(tr => {{
        const cfgOk = cfgSel.selectedIndex === 0 || tr.dataset.cfg === cfgSel.value;
        let stOk = true;
        if (stSel.selectedIndex !== 0) {{
          const v = stSel.value;
          if (v === 'pass') stOk = tr.dataset.status === 'pass';
          else if (v === 'fail') stOk = tr.dataset.status === 'fail';
          else if (v === 'timeout') stOk = tr.dataset.timeout === '1' || tr.dataset.reason === 'timeout';
          else if (v === 'verification_error') stOk = tr.dataset.reason === 'verification_error';
        }}
        const show = cfgOk && stOk;
        tr.style.display = show ? '' : 'none';
        if (show) visible += 1;
      }});
      if (counter) counter.textContent = 'Showing ' + visible + ' of ' + rows.length + ' runs';
    }}
  </script>
</body>
</html>
"""


def generate_reports(
    records: list[BenchmarkRunRecord],
    output_dir: Path,
    task_catalog: dict[str, dict[str, str]] | None = None,
) -> dict[str, Path]:
    """Atomically write results.jsonl, report.md, and report.html into output_dir."""
    output_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = output_dir / "results.jsonl"
    md_path = output_dir / "report.md"
    html_path = output_dir / "report.html"

    jsonl_payload = "".join(rec.to_json() + "\n" for rec in records)
    _atomic_write_text(jsonl_path, jsonl_payload)

    summaries = _aggregate_groups([r for r in records if _is_scorable(r)])
    _atomic_write_text(
        md_path,
        _build_markdown_report(records, summaries, task_catalog=task_catalog),
    )
    _atomic_write_text(
        html_path,
        _build_html_report(records, summaries, task_catalog=task_catalog),
    )
    return {
        "jsonl": jsonl_path,
        "markdown": md_path,
        "html": html_path,
    }


def _resolve_confined_archive_dir(archive_root: Path, artifact_dir: str) -> Path | None:
    if not artifact_dir or not artifact_dir.strip():
        return None
    raw_rel = Path(artifact_dir.strip())
    if raw_rel.is_absolute():
        return None
    try:
        root_resolved = archive_root.resolve()
    except OSError:
        return None
    cur = root_resolved
    for part in raw_rel.parts:
        if part in ("", "."):
            continue
        if part == "..":
            return None
        cur = cur / part
        if os.path.islink(cur):
            return None
    try:
        cand_resolved = cur.resolve()
        cand_resolved.relative_to(root_resolved)
    except (OSError, ValueError):
        return None
    if not cand_resolved.is_dir():
        return None
    return cand_resolved


def _resolve_confined_archive_file(archive_root: Path, art_dir: Path, filename: str) -> Path | None:
    try:
        root_resolved = archive_root.resolve()
    except OSError:
        return None
    cand = art_dir / filename
    if os.path.islink(cand) or not cand.is_file():
        return None
    try:
        cand.resolve().relative_to(root_resolved)
    except (OSError, ValueError):
        return None
    return cand


def rescore_records(
    records: list[BenchmarkRunRecord],
    archive_root: Path,
    *,
    custom_pricing_catalog: dict[str, dict[str, float]] | None = None,
    estimate_unmeasured_cache_writes: bool = False,
    cache_write_ttl: str = "5m",
) -> list[BenchmarkRunRecord]:
    """Non-destructively re-parse saved archive logs and/or re-price existing records."""
    rescored: list[BenchmarkRunRecord] = []
    for rec in records:
        cloned = BenchmarkRunRecord.from_dict(rec.to_dict())
        if cloned.economics.telemetry_source == "missing" or cloned.correctness.failure_reason == "cli_missing":
            rescored.append(cloned)
            continue

        art_dir = _resolve_confined_archive_dir(archive_root, cloned.meta.artifact_dir)
        stdout_file = _resolve_confined_archive_file(archive_root, art_dir, "stdout.log") if art_dir else None
        stderr_file = _resolve_confined_archive_file(archive_root, art_dir, "stderr.log") if art_dir else None
        transcript_file = (
            _resolve_confined_archive_file(archive_root, art_dir, "transcript.jsonl") if art_dir else None
        )

        parsed: dict[str, Any] | None = None
        if stdout_file is not None or transcript_file is not None:
            stdout_text = stdout_file.read_text(encoding="utf-8", errors="ignore") if stdout_file else ""
            stderr_text = stderr_file.read_text(encoding="utf-8", errors="ignore") if stderr_file else ""
            parsed = parse_agent_telemetry(
                stdout=stdout_text,
                stderr=stderr_text,
                edited_files=[],
                relevant_files=[],
                model=cloned.meta.model,
                prompt_text="",
                transcript_path=transcript_file,
                worktree_path=None,
                tool_exit_code=0,
                pricing_override=None,
                custom_pricing_catalog=custom_pricing_catalog,
                tool=cloned.meta.tool,
                allow_host_transcript_lookup=False,
                estimate_unmeasured_cache_writes=estimate_unmeasured_cache_writes,
                cache_write_ttl=cache_write_ttl,
            )

        if parsed is not None:
            tool_mix_sum = (
                int(parsed.get("tool_calls_read", 0))
                + int(parsed.get("tool_calls_edit", 0))
                + int(parsed.get("tool_calls_bash", 0))
                + int(parsed.get("tool_calls_other", 0))
            )
            if tool_mix_sum > 0 or parsed["telemetry_source"] != "estimated":
                cloned = replace(
                    cloned,
                    efficiency=replace(
                        cloned.efficiency,
                        tool_calls_read=int(parsed.get("tool_calls_read", 0)),
                        tool_calls_edit=int(parsed.get("tool_calls_edit", 0)),
                        tool_calls_bash=int(parsed.get("tool_calls_bash", 0)),
                        tool_calls_other=int(parsed.get("tool_calls_other", 0)),
                    ),
                )

        if parsed is not None and parsed["telemetry_source"] != "estimated":
            p_tok = int(parsed["prompt_tokens"])
            c_tok = int(parsed["completion_tokens"])
            new_econ = replace(
                cloned.economics,
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
                token_in_out_ratio=float(parsed["token_in_out_ratio"]),
                estimated_cost_usd=float(parsed["estimated_cost_usd"]),
                uncached_input_tokens=int(parsed["uncached_input_tokens"]),
                cache_read_tokens=int(parsed["cache_read_tokens"]),
                cache_creation_tokens=int(parsed["cache_creation_tokens"]),
                cache_hit_rate=float(parsed["cache_hit_rate"]),
                telemetry_source=str(parsed["telemetry_source"]),
                cost_source=str(parsed["cost_source"]),
                thinking_tokens=int(parsed["thinking_tokens"]),
                cache_creation_1h_tokens=int(parsed["cache_creation_1h_tokens"]),
                turn1_prompt_tokens=int(parsed["turn1_prompt_tokens"]),
                peak_prompt_tokens=int(parsed["peak_prompt_tokens"]),
                cache_write_unmeasured=bool(parsed["cache_write_unmeasured"]),
                estimated_cache_write_tokens=int(parsed["estimated_cache_write_tokens"]),
            )
            rescored.append(replace(cloned, economics=new_econ))
            continue

        repriced = reprice_telemetry_totals(
            model=cloned.meta.model,
            uncached_input_tokens=cloned.economics.uncached_input_tokens,
            cache_read_tokens=cloned.economics.cache_read_tokens,
            cache_creation_tokens=cloned.economics.cache_creation_tokens,
            cache_creation_1h_tokens=cloned.economics.cache_creation_1h_tokens,
            completion_tokens=cloned.economics.completion_tokens,
            telemetry_source=cloned.economics.telemetry_source,
            provider_cost_usd=(
                cloned.economics.estimated_cost_usd
                if cloned.economics.cost_source == "provider"
                else None
            ),
            estimated_cache_write_tokens=cloned.economics.estimated_cache_write_tokens,
            custom_pricing_catalog=custom_pricing_catalog,
            estimate_unmeasured_cache_writes=estimate_unmeasured_cache_writes,
            cache_write_ttl=cache_write_ttl,
        )
        p_tok = int(repriced["prompt_tokens"])
        c_read = int(repriced["cache_read_tokens"])
        comp = cloned.economics.completion_tokens
        new_econ = replace(
            cloned.economics,
            prompt_tokens=p_tok,
            uncached_input_tokens=int(repriced["uncached_input_tokens"]),
            cache_read_tokens=c_read,
            cache_creation_tokens=int(repriced["cache_creation_tokens"]),
            cache_creation_1h_tokens=int(repriced["cache_creation_1h_tokens"]),
            cache_hit_rate=round(c_read / float(p_tok), 4) if p_tok > 0 else 0.0,
            token_in_out_ratio=round(p_tok / float(comp), 2) if comp > 0 else float(p_tok),
            estimated_cost_usd=float(repriced["estimated_cost_usd"]),
            cost_source=str(repriced["cost_source"]),
            cache_write_unmeasured=bool(repriced["cache_write_unmeasured"]),
            estimated_cache_write_tokens=int(repriced["estimated_cache_write_tokens"]),
        )
        rescored.append(replace(cloned, economics=new_econ))
    return rescored


def load_records_from_jsonl(jsonl_path: Path) -> list[BenchmarkRunRecord]:
    records: list[BenchmarkRunRecord] = []
    for line in jsonl_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            records.append(BenchmarkRunRecord.from_dict(json.loads(line)))
    return records
