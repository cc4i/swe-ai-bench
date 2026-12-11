"""Multi-format Benchmark Report Generator (results.jsonl, report.md, report.html)."""

from __future__ import annotations

from collections import Counter, defaultdict
import html
import json
import math
import os
from pathlib import Path
import re
import threading
from typing import Any

from swe_ai_bench.models import BenchmarkRunRecord, normalize_canonical_model
from swe_ai_bench.telemetry import is_telemetry_measured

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
        avg_latency = round(sum(r.economics.wall_clock_seconds for r in runs) / float(total), 2)
        avg_turns = round(sum(r.efficiency.total_turns for r in runs) / float(total), 1)
        avg_precision = round(
            sum(r.efficiency.file_relevance_precision for r in runs) / float(total), 2
        )
        avg_churn = round(sum(r.hygiene.diff_churn_score for r in runs) / float(total), 2)
        total_regressions = sum(r.correctness.regression_delta for r in runs)
        total_lint_warnings = sum(r.hygiene.new_linter_warnings for r in runs)
        timed_out_runs = sum(1 for r in runs if r.economics.timed_out)
        avg_prompt_tokens = int(round(sum(r.economics.prompt_tokens for r in runs) / float(total))) if total else 0
        avg_completion_tokens = (
            int(round(sum(r.economics.completion_tokens for r in runs) / float(total))) if total else 0
        )
        avg_total_tokens = avg_prompt_tokens + avg_completion_tokens

        total_prompt_sum = sum(r.economics.prompt_tokens for r in runs)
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


def _ascii_bar(score_0_to_100: float, width: int = 12) -> str:
    filled = int(round(max(0.0, min(100.0, score_0_to_100)) / 100.0 * width))
    return "█" * filled + "░" * max(0, width - filled)


def _escape_md_cell(text: str) -> str:
    return text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ").replace("|", r"\|")


def _format_latency_with_timeouts(avg_latency_sec: float, timed_out_runs: int) -> str:
    if timed_out_runs > 0:
        return f"{avg_latency_sec}s ({timed_out_runs} ⏱️)"
    return f"{avg_latency_sec}s"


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
    if not failure_counts:
        return "-"
    parts = [f"{k}:{v}" for k, v in failure_counts.items()]
    return ", ".join(parts)


_VERIFICATION_ERROR = "verification_error"


def _is_scorable(rec: BenchmarkRunRecord) -> bool:
    return rec.correctness.failure_reason != _VERIFICATION_ERROR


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


def _build_markdown_report(
    records: list[BenchmarkRunRecord],
    summaries: list[dict[str, Any]],
    task_catalog: dict[str, dict[str, str]] | None = None,
) -> str:
    resolved_summaries = [s for s in summaries if s["resolved"] > 0]
    winner_a1 = max(resolved_summaries, key=lambda s: s.get("composite_score", 0.0)) if resolved_summaries else None
    winner_a2 = max(resolved_summaries, key=lambda s: s.get("quality_score", 0.0)) if resolved_summaries else None
    has_repeats = any(s.get("repeats_observed", 1) > 1 for s in summaries)

    lines: list[str] = [
        "# 🏆 SWE AI Benchmark Report (`swe-ai-bench`)",
        "",
        f"**Total Runs Executed**: `{len(records)}` | **Distinct Configurations**: `{len(summaries)}`",
        "",
    ]
    exclusion_note = _exclusion_note(records)
    if exclusion_note:
        lines.extend([f"> ⚠️ {exclusion_note}", ""])

    if summaries:
        lines.extend(
            [
                "## 0. 🥇 Dual-Angle Overall Winner Scorecard",
                "",
            ]
        )
        if winner_a1 and winner_a2:
            w1_name = _escape_md_cell(_display_name_for_summary(winner_a1))
            w2_name = _escape_md_cell(_display_name_for_summary(winner_a2))
            lines.extend(
                [
                    "We evaluate models across **two distinct engineering lenses**:",
                    "",
                    f"1. **⚡ Angle 1 — Engineering & Speed Winner (`Interactive Pair-Programming`)**: **`{w1_name}`** (`{winner_a1['composite_score']}/100`) — "
                    f"Rewards fast turnaround (`20%` Speed), low token footprint (`10%` Tokens), and targeted file navigation (`15%` Precision) alongside `Pass@1` (`45%`) and `Diff Surgicality` (`10%`).",
                    f"2. **💎 Angle 2 — Pure Accuracy + Code Quality Winner (`Autonomous / Background PRs`)**: **`{w2_name}`** (`{winner_a2['quality_score']}/100`) — "
                    f"Removes wall-clock speed and token volume completely, grading strictly on **`Pass@1` Accuracy (`65%`)**, **Diff Surgicality / Symmetric `1.0x` Churn (`25%`)**, and **Zero-Regression Cleanliness (`10%`)**.",
                    "",
                ]
            )
        else:
            lines.extend(
                [
                    "**No configuration resolved any task.** Sub-scores are reported as `N/A` for zero-resolved configurations.",
                    "",
                ]
            )

        lines.extend(
            [
                "### ⚡ Angle 1 Scorecard: Engineering & Speed Focus (`45% Pass, 20% Speed, 15% Precision, 10% Tokens, 10% Churn`)",
                "",
                "| Rank & Model (`Tool`) | Angle 1 Score | Pass@1 (45%) | Speed (20%) | File Precision (15%) | Token Efficiency (10%) | Diff Surgicality (10%) |",
                "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
            ]
        )
        for idx, s in enumerate(sorted(summaries, key=lambda x: (-x.get("composite_score", 0.0), x["config_id"]))):
            medal = "🥇" if (idx == 0 and s["resolved"] > 0) else ("🥈" if (idx == 1 and s["resolved"] > 0) else ("🥉" if (idx == 2 and s["resolved"] > 0) else "•"))
            disp = _escape_md_cell(_display_name_for_summary(s))
            lat_display = _format_latency_with_timeouts(s["avg_latency_sec"], s.get("timed_out_runs", 0))
            if not s["has_resolved_scores"]:
                speed_cell = f"`N/A` ({lat_display})"
                prec_cell = f"`N/A` ({s['avg_precision']:.2f})"
                tok_cell = f"`N/A` ({s['avg_total_tokens']:,} tok)"
                churn_cell = f"`N/A` ({s['avg_churn']:.2f}x)"
            else:
                speed_cell = f"`{s['speed_score']:.0f}%` ({lat_display})"
                prec_cell = f"`{s['prec_score']:.0f}%` ({s['resolved_avg_precision']:.2f})"
                tok_cell = (
                    f"`{s['tok_score']:.0f}%` ({s['resolved_avg_total_tokens']:,} tok)"
                    if s["tok_eligible"]
                    else f"`N/A (est.)` ({s['resolved_avg_total_tokens']:,} tok)"
                )
                churn_cell = f"`{s['churn_score']:.0f}%` ({s['resolved_avg_churn']:.2f}x)"
            lines.append(
                f"| {medal} **`{disp}`** (`{_escape_md_cell(s['tool'])}`) | "
                f"**`{s['composite_score']}/100`** `{_ascii_bar(s['composite_score'], 10)}` | "
                f"`{s['pass_rate_pct']}%` ({s['resolved']}/{s['runs']}) | "
                f"{speed_cell} | {prec_cell} | {tok_cell} | {churn_cell} |"
            )

        lines.extend(
            [
                "",
                "### 💎 Angle 2 Scorecard: Pure Accuracy + Code Quality Focus (`65% Pass, 25% Diff Surgicality, 10% Zero-Regression Hygiene`)",
                "",
                "| Rank & Model (`Tool`) | Angle 2 Score | Pass@1 (65%) | Diff Surgicality / 1.0x Churn (25%) | Zero-Regression & Lint Hygiene (10%) | Engineering Verdict |",
                "| :--- | :---: | :---: | :---: | :---: | :--- |",
            ]
        )
        for idx, s in enumerate(sorted(summaries, key=lambda x: (-x.get("quality_score", 0.0), x["config_id"]))):
            medal = "🥇" if (idx == 0 and s["resolved"] > 0) else ("🥈" if (idx == 1 and s["resolved"] > 0) else ("🥉" if (idx == 2 and s["resolved"] > 0) else "•"))
            disp = _escape_md_cell(_display_name_for_summary(s))
            reg_n = s["total_regressions"]
            reg_phrase = (
                "zero regressions"
                if reg_n == 0
                else f"{reg_n} regression{'' if reg_n == 1 else 's'}"
            )
            if not s["has_resolved_scores"]:
                verdict = f"0/{s['runs']} resolved ({_escape_md_cell(_format_failure_summary(s['failure_counts']))})"
                churn_a2 = f"`N/A` ({s['avg_churn']:.2f}x churn)"
                hyg_a2 = f"`N/A` ({s['total_regressions']} regressions)"
            else:
                churn_a2 = f"`{s['churn_score']:.0f}%` ({s['resolved_avg_churn']:.2f}x churn)"
                hyg_a2 = f"`{s['hygiene_clean_score']:.0f}%` ({s['total_regressions']} regressions)"
                if idx == 0 and s["pass_rate_pct"] == 100.0 and reg_n == 0:
                    verdict = "100% resolved + tightest, most surgical Git diffs"
                elif idx == 0 and s["pass_rate_pct"] == 100.0:
                    verdict = f"100% resolved + {reg_phrase} (tightest Git diffs)"
                elif s["pass_rate_pct"] == 100.0:
                    verdict = f"100% resolved + {reg_phrase} (slightly larger test diffs)"
                else:
                    verdict = f"{s['resolved']}/{s['runs']} resolved + surgical patches on passing tasks"
            lines.append(
                f"| {medal} **`{disp}`** (`{_escape_md_cell(s['tool'])}`) | "
                f"**`{s['quality_score']}/100`** `{_ascii_bar(s['quality_score'], 10)}` | "
                f"`{s['pass_rate_pct']}%` ({s['resolved']}/{s['runs']}) | "
                f"{churn_a2} | {hyg_a2} | {verdict} |"
            )
        lines.append("")

    # Section 1: Executive Leaderboard
    if has_repeats:
        lines.extend(
            [
                "---",
                "",
                "## 1. Executive Leaderboard (4-Layer Telemetry Summary)",
                "",
                "| Tool | Config / Model | Angle 1 | Angle 2 | Pass@1 (95% CI) | pass@k / pass^k | Resolved | Avg Latency (s) | Avg Tokens (In/Out) | Cache Hit % | File Precision | CPRT ($/Pass) | Diff Churn | Regressions | Failure Reason |",
                "| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |",
            ]
        )
    else:
        lines.extend(
            [
                "---",
                "",
                "## 1. Executive Leaderboard (4-Layer Telemetry Summary)",
                "",
                "| Tool | Model | Angle 1 (Speed/Eng) | Angle 2 (Accuracy/Quality) | Pass@1 (95% CI) | Resolved | Avg Latency (s) | Avg Tokens (In/Out) | Cache Hit % | File Precision | CPRT ($/Pass) | Diff Churn | Regressions | Failure Reason |",
                "| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |",
            ]
        )

    for s in summaries:
        cprt_val = f"${s['cprt_usd']:.4f}" if s["cprt_usd"] is not None else "N/A"
        if s["cprt_usd"] is not None and not s["cprt_eligible"]:
            cprt_val += " (est.)"
        if s.get("pareto_optimal"):
            cprt_val += " ⭐ Pareto"
        lat_display = _format_latency_with_timeouts(s["avg_latency_sec"], s.get("timed_out_runs", 0))
        disp = _escape_md_cell(_display_name_for_summary(s))
        fail_str = _escape_md_cell(_format_failure_summary(s["failure_counts"]))
        pass_cell = f"**{s['pass_rate_pct']}%** `[{s['pass_ci95_low_pct']}%, {s['pass_ci95_high_pct']}%]`"
        if has_repeats:
            rep_cell = f"{s['pass_at_k_pct']}% / {s['pass_pow_k_pct']}%"
            lines.append(
                f"| `{_escape_md_cell(s['tool'])}` | `{disp}` | **`{s['composite_score']}`** | **`{s['quality_score']}`** | "
                f"{pass_cell} | {rep_cell} | {s['resolved']}/{s['runs']} | {lat_display} | "
                f"{s['avg_prompt_tokens']:,}/{s['avg_completion_tokens']:,} | {s['avg_cache_hit_pct']:.1f}% | "
                f"{s['avg_precision']:.2f} | **{cprt_val}** | {s['avg_churn']:.2f}x | {s['total_regressions']} | `{fail_str}` |"
            )
        else:
            lines.append(
                f"| `{_escape_md_cell(s['tool'])}` | `{disp}` | **`{s['composite_score']}`** | **`{s['quality_score']}`** | "
                f"{pass_cell} | {s['resolved']}/{s['runs']} | {lat_display} | "
                f"{s['avg_prompt_tokens']:,}/{s['avg_completion_tokens']:,} | {s['avg_cache_hit_pct']:.1f}% | "
                f"{s['avg_precision']:.2f} | **{cprt_val}** | {s['avg_churn']:.2f}x | {s['total_regressions']} | `{fail_str}` |"
            )

    # Section 2: Task Reference Catalog
    unique_tasks = []
    seen_tasks = set()
    for r in records:
        if r.meta.task not in seen_tasks:
            seen_tasks.add(r.meta.task)
            unique_tasks.append(r.meta.task)

    lines.extend(
        [
            "",
            "---",
            "",
            "## 2. Benchmark Task Catalog (Concise Descriptions & Acceptance Gates)",
            "",
            "| Task ID | Category | Difficulty | Language | Title & Root-Cause Summary | Target Files | Acceptance Criteria |",
            "| :--- | :---: | :---: | :---: | :--- | :--- | :--- |",
        ]
    )
    for tid in unique_tasks:
        tm = _get_task_meta(tid, task_catalog=task_catalog)
        lines.append(
            f"| `{_escape_md_cell(tid)}` | `{_escape_md_cell(tm['category'])}` | **{_escape_md_cell(tm['difficulty'])}** | "
            f"`{_escape_md_cell(tm['language'])}` | **{_escape_md_cell(tm['title'])}** — {_escape_md_cell(tm['summary'])} | "
            f"`{_escape_md_cell(tm['files'])}` | {_escape_md_cell(tm['criteria'])} |"
        )

    # Section 3: Axis 1 Model-vs-Model (Same Tool)
    by_tool: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in summaries:
        by_tool[s["tool"]].append(s)

    lines.extend(
        [
            "",
            "---",
            "",
            "## 3. Axis 1: Model-vs-Model (Same Tool) Comparison",
            "",
            "*Isolates foundation model reasoning, speed, and cost under identical tool harness scaffolding.*",
            "",
        ]
    )
    for tool, tool_runs in sorted(by_tool.items()):
        lines.append(f"### Tool Harness: `{_escape_md_cell(tool)}`")
        lines.append("| Config / Model | Angle 1 (Speed/Eng) | Angle 2 (Pure Quality) | Pass@1 Rate | Avg Latency (s) | CPRT ($/Pass) | Diff Churn |")
        lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: |")
        for tr in tool_runs:
            cprt_str = f"${tr['cprt_usd']:.4f}" if tr["cprt_usd"] is not None else "N/A"
            disp = _escape_md_cell(_display_name_for_summary(tr))
            lines.append(
                f"| `{disp}` | **{tr['composite_score']}** | **{tr['quality_score']}** | {tr['pass_rate_pct']}% | {tr['avg_latency_sec']}s | {cprt_str} | {tr['avg_churn']:.2f}x |"
            )
        lines.append("")

    # Section 4: Axis 2 Cross-Tool (Same Canonical Model)
    by_canonical: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in summaries:
        by_canonical[s["canonical_model"]].append(s)

    lines.extend(
        [
            "---",
            "",
            "## 4. Axis 2: Cross-Tool (Same Model) Comparison",
            "",
            "*Isolates agentic harness context indexing, patch precision, and token overhead holding the canonical base LLM constant.*",
            "",
        ]
    )
    for canon_model, model_runs in sorted(by_canonical.items()):
        lines.append(f"### Foundation Model: `{_escape_md_cell(canon_model)}`")
        lines.append("| Tool Harness | Model / Config | Pass@1 Rate | Avg Turns | File Precision | Cache Hit % | Avg Cost ($) | Diff Churn |")
        lines.append("| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: |")
        for mr in model_runs:
            disp = _escape_md_cell(_display_name_for_summary(mr))
            lines.append(
                f"| `{_escape_md_cell(mr['tool'])}` | `{disp}` | {mr['pass_rate_pct']}% | {mr['avg_turns']} | {mr['avg_precision']:.2f} | "
                f"{mr['avg_cache_hit_pct']:.1f}% | ${mr['avg_cost_usd']:.4f} | {mr['avg_churn']:.2f}x |"
            )
        lines.append("")

    # Section 5: Stratified Breakdown (Category / Difficulty / Language)
    strat = _compute_stratified_breakdowns([r for r in records if _is_scorable(r)], task_catalog=task_catalog)
    lines.extend(
        [
            "---",
            "",
            "## 5. Stratified Breakdown (Category, Difficulty & Language)",
            "",
        ]
    )
    for dim_key, dim_title in (
        ("category", "By Category"),
        ("difficulty", "By Difficulty"),
        ("language", "By Language"),
    ):
        buckets, counts = strat[dim_key]
        if not buckets:
            continue
        lines.append(f"### {dim_title}")
        header = "| Config (`Tool`) | " + " | ".join(_escape_md_cell(b) for b in buckets) + " |"
        sep = "| :--- | " + " | ".join(":---:" for _ in buckets) + " |"
        lines.append(header)
        lines.append(sep)
        for s in summaries:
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

    # Section 6: Per-Task Breakdown
    lines.extend(
        [
            "---",
            "",
            "## 6. Per-Task Run Matrix (Hover over Task ID for description)",
            "",
            "| Run ID | Task | Tool | Model | Trial | Pass@1 | Failure Reason | F2P | Latency (s) | Tokens (In/Out) | Cache Hit % | Telemetry | Diff (+ / -) | Churn | Cost ($) |",
            "| :--- | :--- | :--- | :--- | :---: | :---: | :--- | :---: | :---: | :---: | :---: | :--- | :---: | :---: | :---: |",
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
        lines.append(
            f"| `{_escape_md_cell(r.benchmark_run_id)}` | {task_cell} | `{_escape_md_cell(r.meta.tool)}` | `{_escape_md_cell(r.meta.model)}` | "
            f"{r.meta.trial_index} | {badge_cell} | `{_escape_md_cell(_failure_label(r))}` | {_f2p_cell(r)} | {r.economics.wall_clock_seconds}s | "
            f"{r.economics.prompt_tokens}/{r.economics.completion_tokens} | {round(r.economics.cache_hit_rate * 100.0, 1):.1f}% | "
            f"`{_escape_md_cell(r.economics.telemetry_source)}` | "
            f"+{r.hygiene.lines_added}/-{r.hygiene.lines_deleted} | "
            f"{r.hygiene.diff_churn_score}x | ${r.economics.estimated_cost_usd:.4f} |"
        )

    lines.append("")
    return "\n".join(lines)


def _render_task_hover_badge(
    task_id: str,
    task_catalog: dict[str, dict[str, str]] | None = None,
) -> str:
    tm = _get_task_meta(task_id, task_catalog=task_catalog)
    diff_lower = tm["difficulty"].lower()
    return (
        f'<div class="task-hover-wrap">'
        f'  <code class="task-code">{html.escape(task_id)}</code>'
        f'  <span class="info-dot" aria-label="Task description">ⓘ</span>'
        f'  <div class="task-tooltip" role="tooltip">'
        f'    <div class="tt-header">'
        f'      <span class="tt-id">{html.escape(tm["short_id"])}</span>'
        f'      <span class="tt-diff diff-{html.escape(diff_lower)}">{html.escape(tm["difficulty"])}</span>'
        f'    </div>'
        f'    <div class="tt-title">{html.escape(tm["title"])}</div>'
        f'    <div class="tt-summary">{html.escape(tm["summary"])}</div>'
        f'    <div class="tt-meta"><strong>Category:</strong> {html.escape(tm["category"])} · <strong>Lang:</strong> {html.escape(tm["language"])}</div>'
        f'    <div class="tt-meta"><strong>Files:</strong> <code>{html.escape(tm["files"])}</code></div>'
        f'    <div class="tt-meta"><strong>Gate:</strong> {html.escape(tm["criteria"])}</div>'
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


def _build_html_report(
    records: list[BenchmarkRunRecord],
    summaries: list[dict[str, Any]],
    task_catalog: dict[str, dict[str, str]] | None = None,
) -> str:
    resolved_summaries = [s for s in summaries if s["resolved"] > 0]
    winner_a1 = max(resolved_summaries, key=lambda s: s.get("composite_score", 0.0)) if resolved_summaries else None
    winner_a2 = max(resolved_summaries, key=lambda s: s.get("quality_score", 0.0)) if resolved_summaries else None
    has_repeats = any(s.get("repeats_observed", 1) > 1 for s in summaries)

    fallback_palette = ["#38bdf8", "#a855f7", "#22c55e", "#f59e0b", "#ec4899", "#14b8a6"]

    def _color_for(idx: int) -> str:
        return fallback_palette[idx % len(fallback_palette)]

    winner_section_html = ""
    if summaries:
        if winner_a1 and winner_a2:
            w1_disp = html.escape(_display_name_for_summary(winner_a1))
            w2_disp = html.escape(_display_name_for_summary(winner_a2))
            w2_reg = winner_a2["total_regressions"]
            w2_reg_label = f"{w2_reg} regression{'' if w2_reg == 1 else 's'}"
            dual_angle_cards = f"""
      <div class="angle-callout-grid">
        <div class="angle-box angle-box-1">
          <div class="angle-tag">⚡ ANGLE 1 · INTERACTIVE PAIR-PROGRAMMING</div>
          <div class="angle-title">Engineering &amp; Speed Winner: <code>{w1_disp}</code> ({winner_a1['composite_score']}/100)</div>
          <div class="angle-desc">
            Weights: <strong>45% Pass@1</strong> + <strong>20% Speed</strong> + <strong>15% File Precision</strong> + <strong>10% Token Efficiency</strong> + <strong>10% Diff Surgicality</strong>.<br/>
            <code>{w1_disp}</code> leads by solving <strong>{winner_a1['pass_rate_pct']}% ({winner_a1['resolved']}/{winner_a1['runs']})</strong> in <strong>{winner_a1['avg_latency_sec']}s avg</strong> using <strong>{winner_a1['avg_total_tokens']:,} tokens/task</strong>.
          </div>
        </div>
        <div class="angle-box angle-box-2">
          <div class="angle-tag">💎 ANGLE 2 · AUTONOMOUS / BACKGROUND PRs</div>
          <div class="angle-title">Pure Accuracy + Code Quality Winner: <code>{w2_disp}</code> ({winner_a2['quality_score']}/100)</div>
          <div class="angle-desc">
            Weights: <strong>65% Pass@1</strong> + <strong>25% Diff Surgicality (Symmetric 1.0x Churn)</strong> + <strong>10% Zero-Regression Hygiene</strong> (0% Speed/Tokens).<br/>
            When latency &amp; token volume are ignored, <code>{w2_disp}</code> edges into #1 with <strong>{winner_a2['pass_rate_pct']}% ({winner_a2['resolved']}/{winner_a2['runs']})</strong> Pass@1, <strong>{w2_reg_label}</strong>, and the tightest Git diffs (<strong>{winner_a2['resolved_avg_churn']:.2f}x churn</strong>).
          </div>
        </div>
      </div>
"""
        else:
            dual_angle_cards = """
      <div class="angle-box" style="margin-bottom: 18px; background: rgba(148,163,184,0.08);">
        <div class="angle-tag">⚠️ NO RESOLVED CONFIGURATIONS</div>
        <div class="angle-title">No configuration resolved any task</div>
        <div class="angle-desc">Cohort-relative Speed, Precision, Token Efficiency, and Diff Surgicality sub-scores are marked <strong>N/A</strong> until at least one run resolves.</div>
      </div>
"""

        min_cprt = min(
            (s["cprt_usd"] for s in summaries if s["cprt_usd"] is not None and s["cprt_eligible"]),
            default=None,
        )
        score_cards_html = []
        for idx, s in enumerate(summaries):
            color = _color_for(idx)
            is_a1_win = winner_a1 is not None and s["config_id"] == winner_a1["config_id"]
            is_a2_win = winner_a2 is not None and s["config_id"] == winner_a2["config_id"]
            badges = []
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
            cprt_str = f"${s['cprt_usd']:.4f}" if s["cprt_usd"] is not None else "N/A"
            if s["cprt_usd"] is not None and not s["cprt_eligible"]:
                cprt_str += " (est.)"
            disp_name = html.escape(_display_name_for_summary(s))
            pass_kpi = (
                f"{s['pass_rate_pct']}% ({s['resolved']}/{s['runs']}) [{s['pass_ci95_low_pct']}–{s['pass_ci95_high_pct']}%]"
            )
            score_cards_html.append(
                f'<div class="model-scorecard" data-a1="{s["composite_score"]}" data-a2="{s["quality_score"]}" style="border-top: 4px solid {color};">'
                f'  <div class="sc-top">'
                f'    <div style="display:flex;gap:6px;flex-wrap:wrap;">{"".join(badges)}</div>'
                f'    <span class="pill tool">{html.escape(s["tool"])}</span>'
                f'  </div>'
                f'  <div class="sc-model">{disp_name}</div>'
                f'  <div class="dual-score-strip">'
                f'    <div class="ds-box ds-a1">'
                f'      <span class="ds-label">⚡ Angle 1 (Speed + Eng)</span>'
                f'      <span class="ds-val" style="color:{color};">{s["composite_score"]}<small>/100</small></span>'
                f'      <div class="sc-bar-track"><div class="sc-bar-fill" style="width:{s["composite_score"]}%; background:{color};"></div></div>'
                f'    </div>'
                f'    <div class="ds-box ds-a2">'
                f'      <span class="ds-label">💎 Angle 2 (Pure Accuracy + Quality)</span>'
                f'      <span class="ds-val" style="color:#c084fc;">{s["quality_score"]}<small>/100</small></span>'
                f'      <div class="sc-bar-track"><div class="sc-bar-fill" style="width:{s["quality_score"]}%; background:#c084fc;"></div></div>'
                f'    </div>'
                f'  </div>'
                f'  <div class="sc-kpis">'
                f'    <div><span class="kpi-label">Pass@1</span><strong>{html.escape(pass_kpi)}</strong></div>'
                f'    <div><span class="kpi-label">Diff Churn</span><strong>{s["avg_churn"]:.2f}x</strong></div>'
                f'    <div><span class="kpi-label">Cache Hit</span><strong>{s["avg_cache_hit_pct"]:.1f}%</strong></div>'
                f'    <div><span class="kpi-label">Avg Latency</span><strong>{s["avg_latency_sec"]}s</strong></div>'
                f'    <div><span class="kpi-label">Avg Tokens</span><strong>{s["avg_total_tokens"]:,}</strong></div>'
                f'    <div><span class="kpi-label">Proxy CPRT</span><strong>{html.escape(cprt_str)}</strong></div>'
                f'  </div>'
                f'</div>'
            )

        # Build 6-Dimension Horizontal Comparison Bars
        def _fmt_churn(s: dict[str, Any]) -> str:
            return f"{s['resolved_avg_churn']:.2f}x churn ({s['churn_score']:.0f}%)" if s["has_resolved_scores"] else "N/A"

        def _fmt_hyg(s: dict[str, Any]) -> str:
            return f"{s['total_regressions']} regressions ({s['hygiene_clean_score']:.0f}%)" if s["has_resolved_scores"] else "N/A"

        def _fmt_spd(s: dict[str, Any]) -> str:
            return f"{s['resolved_avg_latency_sec']}s avg ({s['speed_score']:.0f}%)" if s["has_resolved_scores"] else "N/A"

        def _fmt_prec(s: dict[str, Any]) -> str:
            return f"{s['resolved_avg_precision']:.2f} precision ({s['prec_score']:.0f}%)" if s["has_resolved_scores"] else "N/A"

        def _fmt_tok(s: dict[str, Any]) -> str:
            if not s["has_resolved_scores"]:
                return "N/A"
            if not s["tok_eligible"]:
                return f"N/A (est.) ({s['resolved_avg_total_tokens']:,} tok)"
            return f"{s['resolved_avg_total_tokens']:,} tok/task ({s['tok_score']:.0f}%)"

        dimensions = [
            ("Pass@1 Accuracy (Angle 1: 45% | Angle 2: 65%)", "pass_rate_pct", lambda s: f"{s['pass_rate_pct']}% ({s['resolved']}/{s['runs']})"),
            ("Patch Surgicality / 1.0x Diff Churn (Angle 1: 10% | Angle 2: 25%)", "churn_score", _fmt_churn),
            ("Zero-Regression Hygiene (Angle 2: 10%)", "hygiene_clean_score", _fmt_hyg),
            ("Execution Speed (Angle 1: 20%)", "speed_score", _fmt_spd),
            ("File Navigation Precision (Angle 1: 15%)", "prec_score", _fmt_prec),
            ("Raw Token Efficiency (Angle 1: 10%)", "tok_score", _fmt_tok),
        ]
        dim_rows_html = []
        for dim_label, score_key, fmt_fn in dimensions:
            best_val = max(s.get(score_key, 0.0) for s in summaries)
            if best_val <= 0.0:
                win_tag = '<span class="dim-tie">N/A</span>'
            else:
                best_models = [
                    html.escape(_display_name_for_summary(s))
                    for s in summaries
                    if abs(s.get(score_key, 0.0) - best_val) < 0.05
                ]
                win_tag = (
                    f'<span class="dim-tie">🤝 TIE ({", ".join(best_models)})</span>'
                    if len(best_models) > 1
                    else f'<span class="dim-win">🏆 Winner: {best_models[0]}</span>'
                )
            bars_inner = []
            for idx, s in enumerate(summaries):
                color = _color_for(idx)
                val = max(2.0, float(s.get(score_key, 0.0)))
                bars_inner.append(
                    f'<div class="dim-bar-row">'
                    f'  <span class="dim-model-name"><code>{html.escape(_display_name_for_summary(s))}</code></span>'
                    f'  <div class="dim-track">'
                    f'    <div class="dim-fill" style="width:{val}%; background:{color};"></div>'
                    f'  </div>'
                    f'  <span class="dim-val">{html.escape(fmt_fn(s))}</span>'
                    f'</div>'
                )
            dim_rows_html.append(
                f'<div class="dim-group">'
                f'  <div class="dim-header"><span>{html.escape(dim_label)}</span>{win_tag}</div>'
                f'  {"".join(bars_inner)}'
                f'</div>'
            )

        # Build Per-Task Latency & Outcome Visual Comparison Chart keyed by (task_id, config_id)
        tasks_order: list[str] = []
        by_task_cfg: dict[tuple[str, str], list[BenchmarkRunRecord]] = defaultdict(list)
        for r in records:
            if r.meta.task not in tasks_order:
                tasks_order.append(r.meta.task)
            cid = r.meta.config_id or f"{r.meta.tool}:{r.meta.model}"
            by_task_cfg[(r.meta.task, cid)].append(r)

        max_task_lat = max((r.economics.wall_clock_seconds for r in records), default=1.0)
        task_chart_rows = []
        for tid in tasks_order:
            tm = _get_task_meta(tid, task_catalog=task_catalog)
            t_bars = []
            for idx, s in enumerate(summaries):
                disp_name = _display_name_for_summary(s)
                color = _color_for(idx)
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
                        f"{tok_total:,} tok · {rec.hygiene.diff_churn_score}x"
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
                    f'  <span class="dim-model-name"><code>{html.escape(disp_name)}</code></span>'
                    f'  <div class="dim-track">'
                    f'    <div class="dim-fill" style="width:{pct_w:.1f}%; background:{color};"></div>'
                    f'  </div>'
                    f'  <span class="dim-val">{val_html}</span>'
                    f'</div>'
                )
            task_chart_rows.append(
                f'<div class="dim-group">'
                f'  <div class="dim-header">'
                f'    <div>{_render_task_hover_badge(tid, task_catalog=task_catalog)} <span class="task-inline-title">— {html.escape(tm["title"])}</span></div>'
                f'    <span class="tt-diff diff-{html.escape(tm["difficulty"].lower())}">{html.escape(tm["difficulty"])}</span>'
                f'  </div>'
                f'  {"".join(t_bars)}'
                f'</div>'
            )

        pareto_svg = _render_pareto_svg(summaries, fallback_palette)

        winner_section_html = f"""
    <div class="card winner-banner">
      <div class="wb-header-row">
        <div>
          <div class="wb-title">🏆 Dual-Angle Overall Winner &amp; Head-to-Head Scorecard</div>
          <div class="wb-subtitle">Compare models by <strong>Angle 1 (Interactive Speed &amp; Engineering)</strong> vs. <strong>Angle 2 (Pure Accuracy + Code Quality)</strong></div>
        </div>
        <div class="angle-toggle-bar">
          <button class="angle-btn active" onclick="sortCardsByAngle('a1', this)">⚡ Sort by Angle 1: Speed &amp; Eng</button>
          <button class="angle-btn" onclick="sortCardsByAngle('a2', this)">💎 Sort by Angle 2: Pure Accuracy &amp; Quality</button>
        </div>
      </div>
      {dual_angle_cards}
      <div class="scorecard-grid" id="scorecard-grid">
        {''.join(score_cards_html)}
      </div>
      <div class="charts-two-col">
        <div class="chart-panel">
          <h3>📊 6-Dimension Normalized Comparison (Higher = Better)</h3>
          {''.join(dim_rows_html)}
        </div>
        <div class="chart-panel">
          <h3>⏱️ Per-Task Latency &amp; Token Footprint (Hover task ⓘ for details)</h3>
          {''.join(task_chart_rows)}
        </div>
      </div>
      <div class="chart-panel" style="margin-top: 18px;">
        <h3>📈 Accuracy vs. Cost (CPRT) Pareto Frontier</h3>
        {pareto_svg}
      </div>
    </div>
"""

    rows_html = []
    for s in summaries:
        cprt_str = f"${s['cprt_usd']:.4f}" if s["cprt_usd"] is not None else "N/A"
        if s["cprt_usd"] is not None and not s["cprt_eligible"]:
            cprt_str += " (est.)"
        if s.get("pareto_optimal"):
            cprt_str += " ⭐"
        lat_html = html.escape(_format_latency_with_timeouts(s["avg_latency_sec"], s.get("timed_out_runs", 0)))
        disp = html.escape(_display_name_for_summary(s))
        pass_html = (
            f"<strong>{s['pass_rate_pct']}%</strong> [{s['pass_ci95_low_pct']}–{s['pass_ci95_high_pct']}%] "
            f"<small>(p@k {s['pass_at_k_pct']}% / p^k {s['pass_pow_k_pct']}%)</small>"
            if has_repeats
            else f"<strong>{s['pass_rate_pct']}%</strong> ({s['resolved']}/{s['runs']}) <small>[{s['pass_ci95_low_pct']}–{s['pass_ci95_high_pct']}%]</small>"
        )
        rows_html.append(
            f"<tr>"
            f"<td><strong>⚡ {s.get('composite_score', 0.0)}</strong></td>"
            f"<td><strong style='color:#c084fc;'>💎 {s.get('quality_score', 0.0)}</strong></td>"
            f"<td><span class='pill tool'>{html.escape(s['tool'])}</span></td>"
            f"<td><code>{disp}</code></td>"
            f"<td>{pass_html}</td>"
            f"<td>{lat_html}</td>"
            f"<td>{s['avg_prompt_tokens']:,} / {s['avg_completion_tokens']:,}</td>"
            f"<td>{s['avg_cache_hit_pct']:.1f}%</td>"
            f"<td>{s['avg_turns']}</td>"
            f"<td>{s['avg_precision']:.2f}</td>"
            f"<td>${s['avg_cost_usd']:.4f}</td>"
            f"<td><strong>{html.escape(cprt_str)}</strong></td>"
            f"<td>{s['avg_churn']:.2f}x</td>"
            f"<td><code>{html.escape(_format_failure_summary(s['failure_counts']))}</code></td>"
            f"</tr>"
        )

    # Stratified HTML tables
    strat = _compute_stratified_breakdowns([r for r in records if _is_scorable(r)], task_catalog=task_catalog)
    strat_panels: list[str] = []
    for dim_key, dim_title in (
        ("category", "By Category"),
        ("difficulty", "By Difficulty"),
        ("language", "By Language"),
    ):
        buckets, counts = strat[dim_key]
        if not buckets:
            continue
        th_cells = "".join(f"<th>{html.escape(b)}</th>" for b in buckets)
        tr_rows: list[str] = []
        for s in summaries:
            cid = s["config_id"]
            disp = html.escape(_display_name_for_summary(s))
            td_cells = []
            for b in buckets:
                res_n, tot_n = counts.get((cid, b), (0, 0))
                if tot_n == 0:
                    td_cells.append("<td>-</td>")
                else:
                    pct = round((res_n / float(tot_n)) * 100.0, 1)
                    td_cells.append(f"<td>{pct}% ({res_n}/{tot_n})</td>")
            tr_rows.append(
                f"<tr><td><code>{disp}</code> <span class='pill tool'>{html.escape(s['tool'])}</span></td>{''.join(td_cells)}</tr>"
            )
        strat_panels.append(
            f"<div style='margin-bottom:16px;'>"
            f"<h3>{html.escape(dim_title)}</h3>"
            f"<table><thead><tr><th>Config</th>{th_cells}</tr></thead><tbody>{''.join(tr_rows)}</tbody></table>"
            f"</div>"
        )
    strat_card_html = (
        f'<div class="card"><h2>Stratified Breakdown (Category, Difficulty &amp; Language)</h2>{"".join(strat_panels)}</div>'
        if strat_panels
        else ""
    )

    run_rows_html = []
    exclusion_note_html = _exclusion_note(records)
    exclusion_html = (
        f'<p class="subtitle" style="color: var(--warn);">⚠️ {html.escape(exclusion_note_html)}</p>'
        if exclusion_note_html
        else ""
    )
    for r in records:
        status_cls = "pass" if r.correctness.pass_at_1 else "fail"
        status_label = "PASSED" if r.correctness.pass_at_1 else "FAILED"
        timeout_badge = " <span class='status timeout'>⏱️ TIMEOUT</span>" if r.economics.timed_out else ""
        tm = _get_task_meta(r.meta.task, task_catalog=task_catalog)
        run_rows_html.append(
            f"<tr>"
            f"<td>"
            f"  {_render_task_hover_badge(r.meta.task, task_catalog=task_catalog)}"
            f"  <div class='task-sub-caption'>{html.escape(tm['title'])}</div>"
            f"</td>"
            f"<td>{html.escape(r.meta.tool)}</td>"
            f"<td><code>{html.escape(r.meta.model)}</code></td>"
            f"<td>{r.meta.trial_index}</td>"
            f"<td><span class='status {status_cls}'>{status_label}</span>{timeout_badge}</td>"
            f"<td><code>{html.escape(_failure_label(r))}</code></td>"
            f"<td>{html.escape(_f2p_cell(r))}</td>"
            f"<td>{r.economics.wall_clock_seconds}s</td>"
            f"<td>{r.efficiency.total_turns}</td>"
            f"<td>{r.economics.prompt_tokens:,} / {r.economics.completion_tokens:,}</td>"
            f"<td>{round(r.economics.cache_hit_rate * 100.0, 1):.1f}%</td>"
            f"<td>+{r.hygiene.lines_added} / -{r.hygiene.lines_deleted} ({r.hygiene.diff_churn_score}x)</td>"
            f"<td>${r.economics.estimated_cost_usd:.4f}</td>"
            f"</tr>"
        )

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
      padding: 32px;
      line-height: 1.5;
    }}
    .container {{ max-width: 1420px; margin: 0 auto; }}
    h1 {{ margin-top: 0; font-size: 28px; }}
    h2 {{ font-size: 20px; color: var(--accent); margin-top: 0; margin-bottom: 16px; }}
    h3 {{ font-size: 15px; color: #e2e8f0; margin-top: 0; margin-bottom: 14px; }}
    .subtitle {{ color: var(--muted); margin-bottom: 24px; }}
    .card {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 22px;
      margin-bottom: 24px;
      overflow-x: auto;
    }}
    .winner-banner {{
      background: linear-gradient(180deg, rgba(56, 189, 248, 0.08) 0%, rgba(30, 41, 59, 0.95) 100%);
      border: 1px solid rgba(56, 189, 248, 0.35);
    }}
    .wb-header-row {{
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 16px;
      flex-wrap: wrap;
      margin-bottom: 16px;
    }}
    .wb-title {{ font-size: 22px; font-weight: 800; color: #f8fafc; margin-bottom: 4px; }}
    .wb-subtitle {{ color: #cbd5e1; font-size: 13.5px; }}
    .angle-toggle-bar {{ display: flex; gap: 8px; flex-wrap: wrap; }}
    .angle-btn {{
      background: var(--card-alt);
      color: #cbd5e1;
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 8px 14px;
      font-size: 12.5px;
      font-weight: 700;
      cursor: pointer;
      transition: all 0.15s ease;
    }}
    .angle-btn:hover {{ border-color: var(--accent); color: #fff; }}
    .angle-btn.active {{
      background: rgba(56, 189, 248, 0.18);
      border-color: var(--accent);
      color: #38bdf8;
    }}
    .angle-callout-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(440px, 1fr));
      gap: 16px;
      margin-bottom: 20px;
    }}
    .angle-box {{
      border-radius: 10px;
      padding: 15px 18px;
      border: 1px solid var(--border);
    }}
    .angle-box-1 {{
      background: rgba(56, 189, 248, 0.07);
      border-color: rgba(56, 189, 248, 0.35);
    }}
    .angle-box-2 {{
      background: rgba(168, 85, 247, 0.08);
      border-color: rgba(168, 85, 247, 0.4);
    }}
    .angle-tag {{ font-size: 11px; font-weight: 800; letter-spacing: 0.5px; color: var(--muted); margin-bottom: 4px; }}
    .angle-title {{ font-size: 16px; font-weight: 800; color: #f8fafc; margin-bottom: 6px; }}
    .angle-desc {{ font-size: 12.5px; color: #cbd5e1; line-height: 1.45; }}
    .scorecard-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(340px, 1fr));
      gap: 18px;
      margin-bottom: 22px;
    }}
    .model-scorecard {{
      background: var(--card-alt);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 18px;
      transition: transform 0.2s ease, box-shadow 0.2s ease;
    }}
    .sc-top {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px; }}
    .winner-pill {{
      background: rgba(56, 189, 248, 0.18);
      color: #38bdf8;
      border: 1px solid rgba(56, 189, 248, 0.45);
      padding: 3px 10px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 800;
    }}
    .quality-pill {{
      background: rgba(168, 85, 247, 0.2);
      color: #d8b4fe;
      border: 1px solid rgba(168, 85, 247, 0.45);
      padding: 3px 10px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 800;
    }}
    .contender-pill {{
      background: rgba(34, 197, 94, 0.18);
      color: #4ade80;
      border: 1px solid rgba(34, 197, 94, 0.4);
      padding: 3px 10px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 700;
    }}
    .pareto-pill {{
      background: rgba(250, 204, 21, 0.16);
      color: #fde047;
      border: 1px solid rgba(250, 204, 21, 0.4);
      padding: 3px 10px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 700;
    }}
    .timeout-pill {{
      background: rgba(245, 158, 11, 0.18);
      color: #fbbf24;
      border: 1px solid rgba(245, 158, 11, 0.45);
      padding: 3px 10px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 700;
    }}
    .pareto-empty {{ color: var(--muted); font-size: 13px; margin: 0; }}
    .sc-model {{ font-size: 20px; font-weight: 800; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; margin-bottom: 10px; }}
    .dual-score-strip {{
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 10px;
      margin-bottom: 14px;
    }}
    .ds-box {{
      background: rgba(255,255,255,0.03);
      border: 1px solid rgba(255,255,255,0.07);
      border-radius: 8px;
      padding: 10px;
    }}
    .ds-label {{ display: block; font-size: 11px; color: var(--muted); font-weight: 600; margin-bottom: 2px; }}
    .ds-val {{ display: block; font-size: 24px; font-weight: 900; margin-bottom: 6px; }}
    .ds-val small {{ font-size: 12px; color: var(--muted); font-weight: 500; margin-left: 2px; }}
    .sc-bar-track {{ width: 100%; height: 7px; background: rgba(255,255,255,0.08); border-radius: 999px; overflow: hidden; }}
    .sc-bar-fill {{ height: 100%; border-radius: 999px; }}
    .sc-kpis {{
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 10px;
      font-size: 12px;
    }}
    .sc-kpis > div {{
      background: rgba(255,255,255,0.03);
      border: 1px solid rgba(255,255,255,0.06);
      border-radius: 6px;
      padding: 8px;
    }}
    .kpi-label {{ display: block; color: var(--muted); font-size: 11px; margin-bottom: 2px; }}
    .charts-two-col {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(520px, 1fr));
      gap: 18px;
    }}
    .chart-panel {{
      background: var(--card-alt);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 16px;
    }}
    .dim-group {{
      padding: 10px 0;
      border-bottom: 1px solid rgba(255,255,255,0.06);
    }}
    .dim-group:last-child {{ border-bottom: none; }}
    .dim-header {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-size: 12px;
      font-weight: 600;
      color: #cbd5e1;
      margin-bottom: 6px;
    }}
    .dim-win {{ color: #38bdf8; font-size: 11px; font-weight: 700; }}
    .dim-tie {{ color: #4ade80; font-size: 11px; font-weight: 700; }}
    .dim-bar-row {{
      display: grid;
      grid-template-columns: 155px 1fr 220px;
      align-items: center;
      gap: 10px;
      margin: 4px 0;
      font-size: 12px;
    }}
    .dim-track {{
      width: 100%;
      height: 9px;
      background: rgba(255,255,255,0.07);
      border-radius: 999px;
      overflow: hidden;
    }}
    .dim-fill {{ height: 100%; border-radius: 999px; }}
    .dim-val {{ color: #cbd5e1; font-size: 11.5px; text-align: right; white-space: nowrap; }}
    .task-inline-title {{ color: var(--muted); font-weight: 400; font-size: 11.5px; }}
    .task-sub-caption {{ color: var(--muted); font-size: 11.5px; margin-top: 3px; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
    th, td {{ padding: 10px 11px; text-align: left; border-bottom: 1px solid var(--border); vertical-align: middle; }}
    th {{ color: var(--muted); font-weight: 600; }}
    .pill {{
      background: #0284c7;
      color: white;
      padding: 3px 10px;
      border-radius: 999px;
      font-size: 11.5px;
      font-weight: 600;
    }}
    .status {{
      padding: 4px 10px;
      border-radius: 6px;
      font-size: 11.5px;
      font-weight: 700;
    }}
    .status.pass {{ background: rgba(34, 197, 94, 0.2); color: var(--pass); }}
    .status.fail {{ background: rgba(239, 68, 68, 0.2); color: var(--fail); }}
    .status.timeout {{ background: rgba(245, 158, 11, 0.2); color: #fbbf24; margin-left: 4px; }}
    code {{ background: rgba(255,255,255,0.08); padding: 2px 6px; border-radius: 4px; }}
    .task-hover-wrap {{
      position: relative;
      display: inline-flex;
      align-items: center;
      gap: 5px;
      cursor: help;
    }}
    .task-code {{
      border-bottom: 1px dashed rgba(56, 189, 248, 0.6);
      transition: background 0.15s ease, color 0.15s ease;
    }}
    .task-hover-wrap:hover .task-code {{
      background: rgba(56, 189, 248, 0.2);
      color: #38bdf8;
    }}
    .info-dot {{ color: var(--accent); font-size: 12px; opacity: 0.85; }}
    .task-tooltip {{
      visibility: hidden;
      opacity: 0;
      pointer-events: none;
      position: absolute;
      left: 0;
      bottom: calc(100% + 8px);
      width: 390px;
      background: #0b1120;
      border: 1px solid var(--accent);
      border-radius: 10px;
      padding: 12px 14px;
      box-shadow: 0 14px 32px rgba(0, 0, 0, 0.65);
      z-index: 1000;
      transition: opacity 0.16s ease, transform 0.16s ease;
      transform: translateY(4px);
      font-weight: 400;
      white-space: normal;
    }}
    .task-hover-wrap:hover .task-tooltip {{
      visibility: visible;
      opacity: 1;
      transform: translateY(0);
    }}
    .tt-header {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 6px;
    }}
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
    <p class="subtitle">Model-vs-Model (Same Tool) &amp; Cross-Tool 4-Layer Evaluation Matrix · <em>Hover over any Task ID (ⓘ) to inspect its problem statement &amp; test gate</em></p>
    {exclusion_html}
    {winner_section_html}
    <div class="card">
      <h2>Executive Leaderboard (Aggregated by Configuration)</h2>
      <table>
        <thead>
          <tr>
            <th>Angle 1</th>
            <th>Angle 2</th>
            <th>Tool Harness</th>
            <th>Model / Config</th>
            <th>Pass@1 Rate</th>
            <th>Avg Latency</th>
            <th>Avg Tokens (In / Out)</th>
            <th>Cache Hit %</th>
            <th>Avg Turns</th>
            <th>File Precision</th>
            <th>Avg Cost</th>
            <th>CPRT ($/Pass)</th>
            <th>Diff Churn</th>
            <th>Failure Reason</th>
          </tr>
        </thead>
        <tbody>
          {''.join(rows_html)}
        </tbody>
      </table>
    </div>
    {strat_card_html}
    <div class="card">
      <h2>Individual Run Telemetry Matrix (Hover over Task ID for Description)</h2>
      <table>
        <thead>
          <tr>
            <th>Task (Hover ⓘ for Details)</th>
            <th>Tool</th>
            <th>Model</th>
            <th>Trial</th>
            <th>Outcome</th>
            <th>Failure Reason</th>
            <th>F2P</th>
            <th>Latency</th>
            <th>Turns</th>
            <th>Tokens (In / Out)</th>
            <th>Cache Hit %</th>
            <th>Git Diff &amp; Churn</th>
            <th>Est. Cost</th>
          </tr>
        </thead>
        <tbody>
          {''.join(run_rows_html)}
        </tbody>
      </table>
    </div>
  </div>
  <script>
    function sortCardsByAngle(angleKey, btn) {{
      document.querySelectorAll('.angle-btn').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      const grid = document.getElementById('scorecard-grid');
      if (!grid) return;
      const cards = Array.from(grid.querySelectorAll('.model-scorecard'));
      cards.sort((a, b) => parseFloat(b.dataset[angleKey] || '0') - parseFloat(a.dataset[angleKey] || '0'));
      cards.forEach(c => grid.appendChild(c));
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


def load_records_from_jsonl(jsonl_path: Path) -> list[BenchmarkRunRecord]:
    records: list[BenchmarkRunRecord] = []
    for line in jsonl_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            records.append(BenchmarkRunRecord.from_dict(json.loads(line)))
    return records
