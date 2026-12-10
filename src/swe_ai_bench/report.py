"""Multi-format Benchmark Report Generator (results.jsonl, report.md, report.html)."""

from __future__ import annotations

from collections import defaultdict
import html
import json
from pathlib import Path
from typing import Any

from swe_ai_bench.models import BenchmarkRunRecord


DEFAULT_TASK_CATALOG: dict[str, dict[str, str]] = {}

_META_STRING_KEYS = {"short_id", "title", "difficulty", "summary", "criteria", "files"}


def _default_task_meta(task_id: str) -> dict[str, str]:
    short_id = "-".join(task_id.split("-")[:2]) if "-" in task_id else task_id
    return {
        "short_id": short_id,
        "title": task_id.replace("-", " ").title(),
        "difficulty": "Standard",
        "summary": f"Benchmark evaluation task {task_id} verifying functional correctness and diff hygiene.",
        "criteria": "Pass all hidden evaluation tests (exit code 0, 0 regressions).",
        "files": "Target repository source files",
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
        for key in _META_STRING_KEYS:
            val = raw.get(key)
            if isinstance(val, str):
                merged[key] = val
        catalog[entry.name] = merged
    return catalog


def _get_task_meta(
    task_id: str,
    task_catalog: dict[str, dict[str, str]] | None = None,
) -> dict[str, str]:
    if task_catalog and task_id in task_catalog:
        return task_catalog[task_id]
    if task_id in DEFAULT_TASK_CATALOG:
        return DEFAULT_TASK_CATALOG[task_id]
    return _default_task_meta(task_id)


def _aggregate_groups(records: list[BenchmarkRunRecord]) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str], list[BenchmarkRunRecord]] = defaultdict(list)
    for rec in records:
        grouped[(rec.meta.tool, rec.meta.model)].append(rec)

    summaries: list[dict[str, Any]] = []
    for (tool, model), runs in sorted(grouped.items()):
        total = len(runs)
        resolved = sum(1 for r in runs if r.correctness.pass_at_1)
        pass_rate = round((resolved / float(total)) * 100.0, 1) if total else 0.0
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
        summaries.append(
            {
                "tool": tool,
                "model": model,
                "runs": total,
                "resolved": resolved,
                "pass_rate_pct": pass_rate,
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
            }
        )

    # Compute TWO distinct Overall Score Angles (0..100):
    # Angle 1 (Engineering & Speed Focus — Interactive Pair-Programming):
    #   45% Pass@1 + 20% Speed + 15% File Precision + 10% Token Efficiency + 10% Diff Surgicality
    # Angle 2 (Pure Accuracy + Code Quality — Autonomous / Background PR Focus, Zero Speed/Token Penalty):
    #   65% Pass@1 + 25% Diff Surgicality (Low Churn) + 10% Zero-Regression & Lint Cleanliness
    if summaries:
        min_lat = min(max(0.01, s["avg_latency_sec"]) for s in summaries)
        max_prec = max(max(0.01, s["avg_precision"]) for s in summaries)
        min_tok = min(max(1, s["avg_total_tokens"]) for s in summaries)
        min_churn = min(max(0.01, s["avg_churn"]) for s in summaries)
        for s in summaries:
            pass_score = s["pass_rate_pct"]  # 0..100
            speed_score = min(100.0, (min_lat / max(0.01, s["avg_latency_sec"])) * 100.0)
            prec_score = min(100.0, (s["avg_precision"] / max_prec) * 100.0)
            tok_score = min(100.0, (min_tok / float(max(1, s["avg_total_tokens"]))) * 100.0)
            churn_score = (
                min(100.0, (min_churn / max(0.01, s["avg_churn"])) * 100.0)
                if s["avg_churn"] > 0
                else 50.0
            )
            hygiene_clean_score = max(
                0.0,
                100.0 - (s["total_regressions"] * 15.0) - (s.get("total_lint_warnings", 0) * 10.0),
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
            s["speed_score"] = round(speed_score, 1)
            s["prec_score"] = round(prec_score, 1)
            s["tok_score"] = round(tok_score, 1)
            s["churn_score"] = round(churn_score, 1)
            s["hygiene_clean_score"] = round(hygiene_clean_score, 1)
            s["composite_score"] = round(composite_angle_1, 1)
            s["quality_score"] = round(quality_angle_2, 1)

    summaries.sort(
        key=lambda s: (
            -s["pass_rate_pct"],
            -s.get("composite_score", 0.0),
            s["avg_latency_sec"],
        )
    )
    return summaries


def _ascii_bar(score_0_to_100: float, width: int = 12) -> str:
    filled = int(round(max(0.0, min(100.0, score_0_to_100)) / 100.0 * width))
    return "█" * filled + "░" * max(0, width - filled)


def _escape_md_cell(text: str) -> str:
    return text.replace("|", r"\|")


def _format_latency_with_timeouts(avg_latency_sec: float, timed_out_runs: int) -> str:
    if timed_out_runs > 0:
        return f"{avg_latency_sec}s ({timed_out_runs} ⏱️)"
    return f"{avg_latency_sec}s"


def _build_markdown_report(
    records: list[BenchmarkRunRecord],
    summaries: list[dict[str, Any]],
    task_catalog: dict[str, dict[str, str]] | None = None,
) -> str:
    winner_a1 = max(summaries, key=lambda s: s.get("composite_score", 0.0)) if summaries else None
    winner_a2 = max(summaries, key=lambda s: s.get("quality_score", 0.0)) if summaries else None

    lines: list[str] = [
        "# 🏆 SWE AI Benchmark Report (`swe-ai-bench`)",
        "",
        f"**Total Runs Executed**: `{len(records)}` | **Distinct Configurations**: `{len(summaries)}`",
        "",
    ]

    if winner_a1 and winner_a2:
        lines.extend(
            [
                "## 0. 🥇 Dual-Angle Overall Winner Scorecard",
                "",
                "We evaluate models across **two distinct engineering lenses**:",
                "",
                f"1. **⚡ Angle 1 — Engineering & Speed Winner (`Interactive Pair-Programming`)**: **`{winner_a1['model']}`** (`{winner_a1['composite_score']}/100`) — "
                f"Rewards fast turnaround (`20%` Speed), low token footprint (`10%` Tokens), and targeted file navigation (`15%` Precision) alongside `Pass@1` (`45%`) and `Diff Surgicality` (`10%`).",
                f"2. **💎 Angle 2 — Pure Accuracy + Code Quality Winner (`Autonomous / Background PRs`)**: **`{winner_a2['model']}`** (`{winner_a2['quality_score']}/100`) — "
                f"Removes wall-clock speed and token volume completely, grading strictly on **`Pass@1` Accuracy (`65%`)**, **Diff Surgicality / Low Churn (`25%`)**, and **Zero-Regression Cleanliness (`10%`)**.",
                "",
                "### ⚡ Angle 1 Scorecard: Engineering & Speed Focus (`45% Pass, 20% Speed, 15% Precision, 10% Tokens, 10% Churn`)",
                "",
                "| Rank & Model (`Tool`) | Angle 1 Score | Pass@1 (45%) | Speed (20%) | File Precision (15%) | Token Efficiency (10%) | Diff Surgicality (10%) |",
                "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
            ]
        )
        for idx, s in enumerate(sorted(summaries, key=lambda x: -x.get("composite_score", 0.0))):
            medal = "🥇" if idx == 0 else ("🥈" if idx == 1 else "🥉")
            lat_display = _format_latency_with_timeouts(s["avg_latency_sec"], s.get("timed_out_runs", 0))
            lines.append(
                f"| {medal} **`{s['model']}`** (`{s['tool']}`) | "
                f"**`{s['composite_score']}/100`** `{_ascii_bar(s['composite_score'], 10)}` | "
                f"`{s['pass_rate_pct']}%` ({s['resolved']}/{s['runs']}) | "
                f"`{s['speed_score']:.0f}%` ({lat_display}) | "
                f"`{s['prec_score']:.0f}%` ({s['avg_precision']:.2f}) | "
                f"`{s['tok_score']:.0f}%` ({s['avg_total_tokens']:,} tok) | "
                f"`{s['churn_score']:.0f}%` ({s['avg_churn']:.2f}x) |"
            )

        lines.extend(
            [
                "",
                "### 💎 Angle 2 Scorecard: Pure Accuracy + Code Quality Focus (`65% Pass, 25% Diff Surgicality, 10% Zero-Regression Hygiene`)",
                "",
                "| Rank & Model (`Tool`) | Angle 2 Score | Pass@1 (65%) | Diff Surgicality / Low Churn (25%) | Zero-Regression & Lint Hygiene (10%) | Engineering Verdict |",
                "| :--- | :---: | :---: | :---: | :---: | :--- |",
            ]
        )
        for idx, s in enumerate(sorted(summaries, key=lambda x: -x.get("quality_score", 0.0))):
            medal = "🥇" if idx == 0 else ("🥈" if idx == 1 else "🥉")
            reg_n = s["total_regressions"]
            reg_phrase = (
                "zero regressions"
                if reg_n == 0
                else f"{reg_n} regression{'' if reg_n == 1 else 's'}"
            )
            if idx == 0 and s["pass_rate_pct"] == 100.0 and reg_n == 0:
                verdict = "100% resolved + tightest, most surgical Git diffs"
            elif idx == 0 and s["pass_rate_pct"] == 100.0:
                verdict = f"100% resolved + {reg_phrase} (tightest Git diffs)"
            elif s["pass_rate_pct"] == 100.0:
                verdict = f"100% resolved + {reg_phrase} (slightly larger test diffs)"
            else:
                verdict = f"{s['resolved']}/{s['runs']} resolved + surgical patches on passing tasks"
            lines.append(
                f"| {medal} **`{s['model']}`** (`{s['tool']}`) | "
                f"**`{s['quality_score']}/100`** `{_ascii_bar(s['quality_score'], 10)}` | "
                f"`{s['pass_rate_pct']}%` ({s['resolved']}/{s['runs']}) | "
                f"`{s['churn_score']:.0f}%` ({s['avg_churn']:.2f}x churn) | "
                f"`{s['hygiene_clean_score']:.0f}%` ({s['total_regressions']} regressions) | "
                f"{verdict} |"
            )
        lines.append("")

    lines.extend(
        [
            "---",
            "",
            "## 1. Executive Leaderboard (4-Layer Telemetry Summary)",
            "",
            "| Tool | Model | Angle 1 (Speed/Eng) | Angle 2 (Accuracy/Quality) | Pass@1 Rate | Resolved | Avg Latency (s) | Avg Tokens (In/Out) | File Precision | CPRT ($/Pass) | Diff Churn | Regressions |",
            "| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
        ]
    )
    for s in summaries:
        cprt_str = f"${s['cprt_usd']:.4f}" if s["cprt_usd"] is not None else "N/A"
        lat_display = _format_latency_with_timeouts(s["avg_latency_sec"], s.get("timed_out_runs", 0))
        lines.append(
            f"| `{s['tool']}` | `{s['model']}` | **`{s['composite_score']}`** | **`{s['quality_score']}`** | **{s['pass_rate_pct']}%** | {s['resolved']}/{s['runs']} | "
            f"{lat_display} | {s['avg_prompt_tokens']:,}/{s['avg_completion_tokens']:,} | {s['avg_precision']:.2f} | "
            f"**{cprt_str}** | {s['avg_churn']:.2f}x | {s['total_regressions']} |"
        )

    # Task Reference Catalog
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
            "| Task ID | Difficulty | Title & Root-Cause Summary | Target Files | Acceptance Criteria |",
            "| :--- | :---: | :--- | :--- | :--- |",
        ]
    )
    for tid in unique_tasks:
        tm = _get_task_meta(tid, task_catalog=task_catalog)
        lines.append(
            f"| `{tid}` | **{tm['difficulty']}** | **{_escape_md_cell(tm['title'])}** — {_escape_md_cell(tm['summary'])} | `{_escape_md_cell(tm['files'])}` | {_escape_md_cell(tm['criteria'])} |"
        )

    # Axis 1: Model-vs-Model (Same Tool)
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
        lines.append(f"### Tool Harness: `{tool}`")
        lines.append("| Model | Angle 1 (Speed/Eng) | Angle 2 (Pure Quality) | Pass@1 Rate | Avg Latency (s) | CPRT ($/Pass) | Diff Churn |")
        lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: |")
        for tr in tool_runs:
            cprt_str = f"${tr['cprt_usd']:.4f}" if tr["cprt_usd"] is not None else "N/A"
            lines.append(
                f"| `{tr['model']}` | **{tr['composite_score']}** | **{tr['quality_score']}** | {tr['pass_rate_pct']}% | {tr['avg_latency_sec']}s | {cprt_str} | {tr['avg_churn']:.2f}x |"
            )
        lines.append("")

    # Axis 2: Cross-Tool (Same Model)
    by_model: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in summaries:
        by_model[s["model"]].append(s)

    lines.extend(
        [
            "---",
            "",
            "## 4. Axis 2: Cross-Tool (Same Model) Comparison",
            "",
            "*Isolates agentic harness context indexing, patch precision, and token overhead holding the base LLM constant.*",
            "",
        ]
    )
    for model, model_runs in sorted(by_model.items()):
        lines.append(f"### Foundation Model: `{model}`")
        lines.append("| Tool Harness | Pass@1 Rate | Avg Turns | File Precision | Avg Cost ($) | Diff Churn |")
        lines.append("| :--- | :---: | :---: | :---: | :---: | :---: |")
        for mr in model_runs:
            lines.append(
                f"| `{mr['tool']}` | {mr['pass_rate_pct']}% | {mr['avg_turns']} | {mr['avg_precision']:.2f} | "
                f"${mr['avg_cost_usd']:.4f} | {mr['avg_churn']:.2f}x |"
            )
        lines.append("")

    # Per-Task Breakdown
    lines.extend(
        [
            "---",
            "",
            "## 5. Per-Task Run Matrix (Hover over Task ID for description)",
            "",
            "| Run ID | Task | Tool | Model | Pass@1 | Latency (s) | Tokens (In/Out) | Diff (+ / -) | Churn | Cost ($) |",
            "| :--- | :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
        ]
    )
    for r in records:
        badge = "PASS" if r.correctness.pass_at_1 else "FAIL"
        badge_cell = f"**{badge}** (⏱️ TIMEOUT)" if r.economics.timed_out else f"**{badge}**"
        tm = _get_task_meta(r.meta.task, task_catalog=task_catalog)
        hover_title = html.escape(f"{tm['title']}: {tm['summary']} ({tm['criteria']})").replace(
            "|", "&#124;"
        )
        task_cell = f'<abbr title="{hover_title}"><code>{r.meta.task}</code></abbr>'
        lines.append(
            f"| `{r.benchmark_run_id}` | {task_cell} | `{r.meta.tool}` | `{r.meta.model}` | "
            f"{badge_cell} | {r.economics.wall_clock_seconds}s | "
            f"{r.economics.prompt_tokens}/{r.economics.completion_tokens} | "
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
        f'    <div class="tt-meta"><strong>Files:</strong> <code>{html.escape(tm["files"])}</code></div>'
        f'    <div class="tt-meta"><strong>Gate:</strong> {html.escape(tm["criteria"])}</div>'
        f'  </div>'
        f'</div>'
    )


def _build_html_report(
    records: list[BenchmarkRunRecord],
    summaries: list[dict[str, Any]],
    task_catalog: dict[str, dict[str, str]] | None = None,
) -> str:
    winner_a1 = max(summaries, key=lambda s: s.get("composite_score", 0.0)) if summaries else None
    winner_a2 = max(summaries, key=lambda s: s.get("quality_score", 0.0)) if summaries else None

    winner_section_html = ""
    if winner_a1 and winner_a2:
        fallback_palette = ["#38bdf8", "#a855f7", "#22c55e", "#f59e0b", "#ec4899", "#14b8a6"]

        def _color_for(idx: int) -> str:
            return fallback_palette[idx % len(fallback_palette)]

        w2_reg = winner_a2["total_regressions"]
        w2_reg_label = f"{w2_reg} regression{'' if w2_reg == 1 else 's'}"
        # Build Angle 1 & Angle 2 Hero Callout Cards
        dual_angle_cards = f"""
      <div class="angle-callout-grid">
        <div class="angle-box angle-box-1">
          <div class="angle-tag">⚡ ANGLE 1 · INTERACTIVE PAIR-PROGRAMMING</div>
          <div class="angle-title">Engineering &amp; Speed Winner: <code>{html.escape(winner_a1['model'])}</code> ({winner_a1['composite_score']}/100)</div>
          <div class="angle-desc">
            Weights: <strong>45% Pass@1</strong> + <strong>20% Speed</strong> + <strong>15% File Precision</strong> + <strong>10% Token Efficiency</strong> + <strong>10% Diff Surgicality</strong>.<br/>
            <code>{html.escape(winner_a1['model'])}</code> leads by solving <strong>{winner_a1['pass_rate_pct']}% ({winner_a1['resolved']}/{winner_a1['runs']})</strong> in <strong>{winner_a1['avg_latency_sec']}s avg</strong> using <strong>{winner_a1['avg_total_tokens']:,} tokens/task</strong>.
          </div>
        </div>
        <div class="angle-box angle-box-2">
          <div class="angle-tag">💎 ANGLE 2 · AUTONOMOUS / BACKGROUND PRs</div>
          <div class="angle-title">Pure Accuracy + Code Quality Winner: <code>{html.escape(winner_a2['model'])}</code> ({winner_a2['quality_score']}/100)</div>
          <div class="angle-desc">
            Weights: <strong>65% Pass@1</strong> + <strong>25% Diff Surgicality (Low Churn)</strong> + <strong>10% Zero-Regression Hygiene</strong> (0% Speed/Tokens).<br/>
            When latency &amp; token volume are ignored, <code>{html.escape(winner_a2['model'])}</code> edges into #1 with <strong>{winner_a2['pass_rate_pct']}% ({winner_a2['resolved']}/{winner_a2['runs']})</strong> Pass@1, <strong>{w2_reg_label}</strong>, and the tightest Git diffs (<strong>{winner_a2['avg_churn']:.2f}x churn</strong>).
          </div>
        </div>
      </div>
"""

        min_cprt = min((s["cprt_usd"] for s in summaries if s["cprt_usd"] is not None), default=None)
        score_cards_html = []
        for idx, s in enumerate(summaries):
            color = _color_for(idx)
            is_a1_win = (s["tool"], s["model"]) == (winner_a1["tool"], winner_a1["model"])
            is_a2_win = (s["tool"], s["model"]) == (winner_a2["tool"], winner_a2["model"])
            badges = []
            if is_a1_win:
                badges.append('<span class="winner-pill">🏆 #1 Speed &amp; Eng</span>')
            if is_a2_win:
                badges.append('<span class="quality-pill">💎 #1 Pure Accuracy &amp; Quality</span>')
            if (
                min_cprt is not None
                and s["cprt_usd"] is not None
                and abs(s["cprt_usd"] - min_cprt) < 1e-9
            ):
                badges.append(
                    f'<span class="contender-pill">💰 Lowest CPRT (${s["cprt_usd"]:.4f}/Pass)</span>'
                )
            if not badges:
                badges.append('<span class="contender-pill">⚖️ Contender</span>')
            if s.get("timed_out_runs", 0) > 0:
                badges.append(
                    f'<span class="timeout-pill">⏱️ {s["timed_out_runs"]}/{s["runs"]} Timed Out</span>'
                )
            cprt_str = f"${s['cprt_usd']:.4f}" if s["cprt_usd"] is not None else "N/A"
            score_cards_html.append(
                f'<div class="model-scorecard" data-a1="{s["composite_score"]}" data-a2="{s["quality_score"]}" style="border-top: 4px solid {color};">'
                f'  <div class="sc-top">'
                f'    <div style="display:flex;gap:6px;flex-wrap:wrap;">{"".join(badges)}</div>'
                f'    <span class="pill tool">{html.escape(s["tool"])}</span>'
                f'  </div>'
                f'  <div class="sc-model">{html.escape(s["model"])}</div>'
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
                f'    <div><span class="kpi-label">Pass@1</span><strong>{s["pass_rate_pct"]}% ({s["resolved"]}/{s["runs"]})</strong></div>'
                f'    <div><span class="kpi-label">Diff Churn</span><strong>{s["avg_churn"]:.2f}x</strong></div>'
                f'    <div><span class="kpi-label">Regressions</span><strong>{s["total_regressions"]}</strong></div>'
                f'    <div><span class="kpi-label">Avg Latency</span><strong>{s["avg_latency_sec"]}s</strong></div>'
                f'    <div><span class="kpi-label">Avg Tokens</span><strong>{s["avg_total_tokens"]:,}</strong></div>'
                f'    <div><span class="kpi-label">Proxy CPRT</span><strong>{cprt_str}</strong></div>'
                f'  </div>'
                f'</div>'
            )

        # Build 6-Dimension Horizontal Comparison Bars
        dimensions = [
            ("Pass@1 Accuracy (Angle 1: 45% | Angle 2: 65%)", "pass_rate_pct", lambda s: f"{s['pass_rate_pct']}% ({s['resolved']}/{s['runs']})"),
            ("Patch Surgicality / Low Diff Churn (Angle 1: 10% | Angle 2: 25%)", "churn_score", lambda s: f"{s['avg_churn']:.2f}x churn ({s['churn_score']:.0f}%)"),
            ("Zero-Regression Hygiene (Angle 2: 10%)", "hygiene_clean_score", lambda s: f"{s['total_regressions']} regressions ({s['hygiene_clean_score']:.0f}%)"),
            ("Execution Speed (Angle 1: 20%)", "speed_score", lambda s: f"{s['avg_latency_sec']}s avg ({s['speed_score']:.0f}%)"),
            ("File Navigation Precision (Angle 1: 15%)", "prec_score", lambda s: f"{s['avg_precision']:.2f} precision ({s['prec_score']:.0f}%)"),
            ("Raw Token Efficiency (Angle 1: 10%)", "tok_score", lambda s: f"{s['avg_total_tokens']:,} tok/task ({s['tok_score']:.0f}%)"),
        ]
        dim_rows_html = []
        for dim_label, score_key, fmt_fn in dimensions:
            best_val = max(s.get(score_key, 0.0) for s in summaries)
            best_models = [s["model"] for s in summaries if abs(s.get(score_key, 0.0) - best_val) < 0.05]
            win_tag = (
                f'<span class="dim-tie">🤝 TIE ({", ".join(best_models)})</span>'
                if len(best_models) > 1
                else f'<span class="dim-win">🏆 Winner: {html.escape(best_models[0])}</span>'
            )
            bars_inner = []
            for idx, s in enumerate(summaries):
                color = _color_for(idx)
                val = max(2.0, float(s.get(score_key, 0.0)))
                bars_inner.append(
                    f'<div class="dim-bar-row">'
                    f'  <span class="dim-model-name"><code>{html.escape(s["model"])}</code></span>'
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

        # Build Per-Task Latency & Outcome Visual Comparison Chart
        tasks_order = []
        by_task_model: dict[tuple[str, str, str], BenchmarkRunRecord] = {}
        for r in records:
            if r.meta.task not in tasks_order:
                tasks_order.append(r.meta.task)
            by_task_model[(r.meta.task, r.meta.tool, r.meta.model)] = r

        max_task_lat = max((r.economics.wall_clock_seconds for r in records), default=1.0)
        task_chart_rows = []
        for tid in tasks_order:
            tm = _get_task_meta(tid, task_catalog=task_catalog)
            t_bars = []
            for idx, s in enumerate(summaries):
                m_name = s["model"]
                color = _color_for(idx)
                rec = by_task_model.get((tid, s["tool"], m_name))
                if not rec:
                    continue
                pct_w = max(3.0, min(100.0, (rec.economics.wall_clock_seconds / max(1.0, max_task_lat)) * 100.0))
                status_icon = "✅" if rec.correctness.pass_at_1 else "❌"
                timeout_mark = " ⏱️" if rec.economics.timed_out else ""
                tok_total = rec.economics.prompt_tokens + rec.economics.completion_tokens
                t_bars.append(
                    f'<div class="dim-bar-row">'
                    f'  <span class="dim-model-name"><code>{html.escape(m_name)}</code></span>'
                    f'  <div class="dim-track">'
                    f'    <div class="dim-fill" style="width:{pct_w:.1f}%; background:{color};"></div>'
                    f'  </div>'
                    f'  <span class="dim-val">{status_icon} <strong>{rec.economics.wall_clock_seconds:.1f}s{timeout_mark}</strong> · {tok_total:,} tok · {rec.hygiene.diff_churn_score}x</span>'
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
    </div>
"""

    rows_html = []
    for idx, s in enumerate(summaries):
        cprt_str = f"${s['cprt_usd']:.4f}" if s["cprt_usd"] is not None else "N/A"
        lat_html = _format_latency_with_timeouts(s["avg_latency_sec"], s.get("timed_out_runs", 0))
        rows_html.append(
            f"<tr>"
            f"<td><strong>⚡ {s.get('composite_score', 0.0)}</strong></td>"
            f"<td><strong style='color:#c084fc;'>💎 {s.get('quality_score', 0.0)}</strong></td>"
            f"<td><span class='pill tool'>{html.escape(s['tool'])}</span></td>"
            f"<td><code>{html.escape(s['model'])}</code></td>"
            f"<td><strong>{s['pass_rate_pct']}%</strong> ({s['resolved']}/{s['runs']})</td>"
            f"<td>{lat_html}</td>"
            f"<td>{s['avg_prompt_tokens']:,} / {s['avg_completion_tokens']:,}</td>"
            f"<td>{s['avg_turns']}</td>"
            f"<td>{s['avg_precision']:.2f}</td>"
            f"<td>${s['avg_cost_usd']:.4f}</td>"
            f"<td><strong>{cprt_str}</strong></td>"
            f"<td>{s['avg_churn']:.2f}x</td>"
            f"</tr>"
        )

    run_rows_html = []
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
            f"<td><span class='status {status_cls}'>{status_label}</span>{timeout_badge}</td>"
            f"<td>{r.economics.wall_clock_seconds}s</td>"
            f"<td>{r.efficiency.total_turns}</td>"
            f"<td>{r.economics.prompt_tokens:,} / {r.economics.completion_tokens:,}</td>"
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
    .container {{ max-width: 1380px; margin: 0 auto; }}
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
    .timeout-pill {{
      background: rgba(245, 158, 11, 0.18);
      color: #fbbf24;
      border: 1px solid rgba(245, 158, 11, 0.45);
      padding: 3px 10px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 700;
    }}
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
      grid-template-columns: 155px 1fr 205px;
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
    table {{ width: 100%; border-collapse: collapse; font-size: 13.5px; }}
    th, td {{ padding: 11px 12px; text-align: left; border-bottom: 1px solid var(--border); vertical-align: middle; }}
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
    /* Interactive Task Hover Tooltip */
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
    .info-dot {{
      color: var(--accent);
      font-size: 12px;
      opacity: 0.85;
    }}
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
    {winner_section_html}
    <div class="card">
      <h2>Executive Leaderboard (Aggregated by Tool &amp; Model)</h2>
      <table>
        <thead>
          <tr>
            <th>Angle 1 (Speed/Eng)</th>
            <th>Angle 2 (Pure Quality)</th>
            <th>Tool Harness</th>
            <th>Model</th>
            <th>Pass@1 Rate</th>
            <th>Avg Latency</th>
            <th>Avg Tokens (In / Out)</th>
            <th>Avg Turns</th>
            <th>File Precision</th>
            <th>Avg Cost</th>
            <th>CPRT ($/Pass)</th>
            <th>Diff Churn</th>
          </tr>
        </thead>
        <tbody>
          {''.join(rows_html)}
        </tbody>
      </table>
    </div>
    <div class="card">
      <h2>Individual Run Telemetry Matrix (Hover over Task ID for Description)</h2>
      <table>
        <thead>
          <tr>
            <th>Task (Hover ⓘ for Details)</th>
            <th>Tool</th>
            <th>Model</th>
            <th>Outcome</th>
            <th>Latency</th>
            <th>Turns</th>
            <th>Tokens (In / Out)</th>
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
    """Write results.jsonl, report.md, and report.html into output_dir."""
    output_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = output_dir / "results.jsonl"
    md_path = output_dir / "report.md"
    html_path = output_dir / "report.html"

    with open(jsonl_path, "w", encoding="utf-8") as f:
        for rec in records:
            f.write(rec.to_json() + "\n")

    summaries = _aggregate_groups(records)
    md_path.write_text(
        _build_markdown_report(records, summaries, task_catalog=task_catalog),
        encoding="utf-8",
    )
    html_path.write_text(
        _build_html_report(records, summaries, task_catalog=task_catalog),
        encoding="utf-8",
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
