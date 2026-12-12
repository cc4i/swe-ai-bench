"""TDD test suite for 4-Tier Progressive Disclosure reports & expanded metrics."""

from __future__ import annotations

import html as html_lib
import json
from pathlib import Path
import re
import shutil
import statistics
import tempfile
import unittest

from swe_ai_bench.models import (
    BenchmarkRunRecord,
    CorrectnessMetrics,
    EconomicsMetrics,
    EfficiencyMetrics,
    HygieneMetrics,
    RunMeta,
)


def _make_rec(
    *,
    task: str = "TASK-1",
    tool: str = "antigravity",
    model: str = "opus-5.5-high",
    config_id: str = "",
    label: str = "",
    canonical_model: str = "",
    trial_index: int = 1,
    passed: bool = True,
    failure_reason: str | None = None,
    f2p_passed: int = 2,
    f2p_total: int = 2,
    regressions: int = 0,
    verification_exit_code: int | None = None,
    tests_passed: int | None = None,
    tests_failed: int | None = None,
    turns: int = 3,
    patch_failures: int = 0,
    files_inspected: int = 4,
    files_edited: int = 2,
    precision: float = 0.8,
    self_correction: float = 1.0,
    hook_denials: int = 0,
    prompt_tokens: int = 50_000,
    completion_tokens: int = 1_000,
    cache_read_tokens: int = 40_000,
    uncached_input_tokens: int | None = None,
    latency: float = 20.0,
    timed_out: bool = False,
    cost: float = 0.10,
    telemetry_source: str = "native",
    cost_source: str = "pricing_table",
    lines_added: int = 12,
    lines_deleted: int = 4,
    churn: float = 1.0,
    dep_hallucinations: int = 0,
    lint_warnings: int = 0,
) -> BenchmarkRunRecord:
    fr = failure_reason if failure_reason is not None else ("passed" if passed else "test_failed")
    cid = config_id or f"{tool}:{model}"
    uncached = (
        uncached_input_tokens
        if uncached_input_tokens is not None
        else max(0, prompt_tokens - cache_read_tokens)
    )
    cache_hit = round(cache_read_tokens / float(prompt_tokens), 4) if prompt_tokens > 0 else 0.0
    v_code = verification_exit_code if verification_exit_code is not None else (0 if passed else 1)
    t_pass = tests_passed if tests_passed is not None else (2 if passed else 0)
    t_fail = tests_failed if tests_failed is not None else (0 if passed else 1)
    return BenchmarkRunRecord(
        benchmark_run_id=f"{cid}-{task}-t{trial_index}",
        timestamp="2026-12-11T00:00:00Z",
        meta=RunMeta(
            repo_path="/tmp/repo",
            base_commit="abc123",
            task=task,
            tool=tool,
            model=model,
            config_id=cid,
            label=label,
            canonical_model=canonical_model,
            trial_index=trial_index,
        ),
        correctness=CorrectnessMetrics(
            pass_at_1=passed,
            tests_passed=t_pass,
            tests_failed=t_fail,
            regression_delta=regressions,
            verification_exit_code=v_code,
            failure_reason=fr,
            fail_to_pass_passed=f2p_passed,
            fail_to_pass_total=f2p_total,
        ),
        efficiency=EfficiencyMetrics(
            total_turns=turns,
            patch_application_failures=patch_failures,
            files_inspected=files_inspected,
            files_edited=files_edited,
            file_relevance_precision=precision,
            error_self_correction_ratio=self_correction,
            hook_denials=hook_denials,
        ),
        economics=EconomicsMetrics(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            token_in_out_ratio=round(prompt_tokens / float(max(1, completion_tokens)), 2),
            wall_clock_seconds=latency,
            timed_out=timed_out,
            estimated_cost_usd=cost,
            uncached_input_tokens=uncached,
            cache_read_tokens=cache_read_tokens,
            cache_creation_tokens=0,
            cache_hit_rate=cache_hit,
            telemetry_source=telemetry_source,
            cost_source=cost_source,
        ),
        hygiene=HygieneMetrics(
            lines_added=lines_added,
            lines_deleted=lines_deleted,
            ground_truth_lines_changed=max(1, lines_added + lines_deleted),
            diff_churn_score=churn,
            dependency_hallucination_count=dep_hallucinations,
            new_linter_warnings=lint_warnings,
        ),
    )


class TestGroup1PureHelpersAndAggregations(unittest.TestCase):
    def test_percentile_r7_boundaries_and_spec_values(self) -> None:
        from swe_ai_bench.report import _percentile_r7

        self.assertEqual(_percentile_r7([], 50.0), 0.0)
        self.assertEqual(_percentile_r7([], 95.0), 0.0)
        self.assertEqual(_percentile_r7([0.0], 50.0), 0.0)
        self.assertEqual(_percentile_r7([42.5], 95.0), 42.5)
        self.assertEqual(_percentile_r7([42.567], 50.0), 42.57)

        # Matches statistics.median at q=50 for even and odd cohorts
        for sample in ([80.0, 120.0], [10.0, 20.0, 30.0], [60.0, 80.0, 100.0, 600.0], [5.0, 1.0, 9.0, 3.0, 7.0]):
            self.assertAlmostEqual(_percentile_r7(sample, 50.0), round(statistics.median(sample), 2), places=2)

        # Spec Scenario 2.3 exact check: unsorted input [600, 60, 100, 80]
        self.assertEqual(_percentile_r7([600.0, 60.0, 100.0, 80.0], 50.0), 90.0)
        self.assertEqual(_percentile_r7([600.0, 60.0, 100.0, 80.0], 95.0), 525.0)

        # q clamping outside [0, 100]
        self.assertEqual(_percentile_r7([10.0, 50.0], -10.0), 10.0)
        self.assertEqual(_percentile_r7([10.0, 50.0], 150.0), 50.0)

    def test_format_compact_tokens_all_boundaries(self) -> None:
        from swe_ai_bench.report import _format_compact_tokens

        cases = [
            (0, "0"),
            (999, "999"),
            (1_000, "1.0k"),
            (1_250, "1.2k"),
            (99_949, "99.9k"),
            (99_950, "100k"),
            (999_499, "999k"),
            (999_500, "1.00M"),
            (1_000_000, "1.00M"),
            (2_345_000, "2.35M"),
            (-500, "-500"),
            (-1_500, "-1.5k"),
            (-1_250_000, "-1.25M"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(_format_compact_tokens(raw), expected)

    def test_failure_formatters_and_canonical_ordering(self) -> None:
        from swe_ai_bench.report import (
            _FAILURE_REASON_COLORS,
            _FAILURE_REASON_FALLBACK_COLOR,
            _FAILURE_REASON_ORDER,
            _FALLBACK_PALETTE,
            _format_compact_failure_summary,
            _format_failure_summary,
            _format_latency_with_timeouts,
            _ordered_failure_items,
        )

        self.assertEqual(
            _FAILURE_REASON_ORDER,
            (
                "passed",
                "test_failed",
                "timeout",
                "no_edits",
                "hook_blocked",
                "tool_error",
                "patch_apply_failed",
                "cli_missing",
                "verification_error",
            ),
        )
        self.assertEqual(len(_FAILURE_REASON_COLORS), 9)
        self.assertEqual(_FAILURE_REASON_FALLBACK_COLOR, "#475569")
        self.assertEqual(_FALLBACK_PALETTE[0], "#38bdf8")

        self.assertEqual(_format_compact_failure_summary({}), "-")
        self.assertEqual(_format_compact_failure_summary({"passed": 0}), "-")
        self.assertEqual(_format_compact_failure_summary({"passed": 3}), "all passed (3/3)")
        self.assertEqual(
            _format_compact_failure_summary(
                {"zeta_custom": 1, "timeout": 2, "passed": 5, "test_failed": 1, "alpha_custom": 3, "hook_blocked": 1}
            ),
            "test_failed:1, timeout:2, hook_blocked:1, alpha_custom:3, zeta_custom:1",
        )
        self.assertEqual(_format_failure_summary({}), "-")
        self.assertEqual(
            _format_failure_summary({"timeout": 1, "passed": 2, "custom_err": 1, "test_failed": 3}),
            "passed:2, test_failed:3, timeout:1, custom_err:1",
        )
        self.assertEqual(
            _ordered_failure_items({"passed": 2, "timeout": 0, "no_edits": 1}, include_passed=False),
            [("no_edits", 1)],
        )
        self.assertEqual(_format_latency_with_timeouts(2.0, 0), "2.0s")
        self.assertEqual(_format_latency_with_timeouts(84.04, 0), "84.0s")
        self.assertEqual(_format_latency_with_timeouts(300.1, 1), "300.1s (1 ⏱️)")

    def test_sorted_summaries_by_angle1_multi_key_tie_breaking(self) -> None:
        from swe_ai_bench.report import _sorted_summaries_by_angle1

        items = [
            {"config_id": "z-cfg", "composite_score": 80.0, "pass_rate_pct": 100.0, "avg_latency_sec": 10.0},
            {"config_id": "a-cfg", "composite_score": 80.0, "pass_rate_pct": 100.0, "avg_latency_sec": 10.0},
            {"config_id": "fast-cfg", "composite_score": 80.0, "pass_rate_pct": 100.0, "avg_latency_sec": 5.0},
            {"config_id": "low-pass", "composite_score": 80.0, "pass_rate_pct": 50.0, "avg_latency_sec": 1.0},
            {"config_id": "top-a1", "composite_score": 95.0, "pass_rate_pct": 50.0, "avg_latency_sec": 99.0},
        ]
        ordered = [s["config_id"] for s in _sorted_summaries_by_angle1(items)]
        self.assertEqual(ordered, ["top-a1", "fast-cfg", "a-cfg", "z-cfg", "low-pass"])

    def test_compute_run_scope_meta_full_ragged_empty_and_excluded(self) -> None:
        from swe_ai_bench.report import _aggregate_groups, _compute_run_scope_meta

        # Empty
        empty_meta = _compute_run_scope_meta([], [])
        self.assertEqual(empty_meta["total_runs"], 0)
        self.assertEqual(empty_meta["scorable_runs"], 0)
        self.assertEqual(empty_meta["max_trials"], 0)
        self.assertEqual(empty_meta["languages"], [])
        self.assertEqual(empty_meta["scope_text"], "0 Runs (0 Tasks · 0 Configs · up to 0 Trial(s))")

        # Full symmetric grid: 2 tasks x 2 configs x 2 trials = 8 runs
        catalog = {
            "T1": {"language": "python", "files": "a.py"},
            "T2": {"language": "go", "files": "b.go"},
        }
        full_recs = [
            _make_rec(task=t, config_id=c, trial_index=tr, timed_out=(t == "T2" and tr == 2 and c == "c1"))
            for t in ("T1", "T2")
            for c in ("c1", "c2")
            for tr in (1, 2)
        ]
        full_sums = _aggregate_groups(full_recs)
        full_meta = _compute_run_scope_meta(full_recs, full_sums, task_catalog=catalog)
        self.assertEqual(full_meta["scope_text"], "2 Tasks × 2 Configs × 2 Trial(s) = 8 Runs")
        self.assertEqual(full_meta["total_timed_out"], 1)
        self.assertEqual(full_meta["languages"], ["go", "python"])

        # Ragged + excluded verification_error
        ragged_recs = [
            _make_rec(task="T1", config_id="c1", trial_index=1),
            _make_rec(task="T1", config_id="c1", trial_index=2),
            _make_rec(task="T2", config_id="c2", trial_index=1, passed=False, failure_reason="verification_error", timed_out=True),
        ]
        ragged_sums = _aggregate_groups([r for r in ragged_recs if r.correctness.failure_reason != "verification_error"])
        ragged_meta = _compute_run_scope_meta(ragged_recs, ragged_sums, task_catalog=catalog)
        self.assertEqual(ragged_meta["total_runs"], 3)
        self.assertEqual(ragged_meta["scorable_runs"], 2)
        self.assertEqual(ragged_meta["scorable_configs"], 1)
        self.assertEqual(ragged_meta["total_timed_out"], 0)  # excluded run's timeout not counted in scorable timeouts
        self.assertEqual(
            ragged_meta["scope_text"],
            "3 Runs (2 Tasks · 2 Configs · up to 2 Trial(s)) (2 scorable)",
        )

    def test_aggregate_groups_27_additive_metrics_spec_scenarios_2_1_to_2_4(self) -> None:
        from swe_ai_bench.report import _aggregate_groups

        # Spec Scenario 2.1: exact Four-Pillar outcome & cost/token aggregations
        s21_records = [
            _make_rec(
                task="T1",
                config_id="cfg-21",
                passed=True,
                f2p_passed=3,
                f2p_total=3,
                regressions=0,
                lint_warnings=0,
                dep_hallucinations=0,
                cost=1.00,
                prompt_tokens=490_000,
                completion_tokens=10_000,
                cache_read_tokens=441_000,
                uncached_input_tokens=49_000,
                lines_added=20,
                lines_deleted=4,
                telemetry_source="native",
                cost_source="pricing_table",
            ),
            _make_rec(
                task="T2",
                config_id="cfg-21",
                passed=True,
                f2p_passed=2,
                f2p_total=2,
                regressions=0,
                lint_warnings=0,
                dep_hallucinations=0,
                cost=1.00,
                prompt_tokens=490_000,
                completion_tokens=10_000,
                cache_read_tokens=441_000,
                uncached_input_tokens=49_000,
                lines_added=10,
                lines_deleted=2,
                telemetry_source="native",
                cost_source="pricing_table",
            ),
            _make_rec(
                task="T3",
                config_id="cfg-21",
                passed=False,
                f2p_passed=1,
                f2p_total=3,
                regressions=2,
                lint_warnings=3,
                dep_hallucinations=1,
                cost=1.00,
                prompt_tokens=490_000,
                completion_tokens=10_000,
                cache_read_tokens=441_000,
                uncached_input_tokens=49_000,
                lines_added=6,
                lines_deleted=2,
                telemetry_source="native",
                cost_source="pricing_table",
            ),
            _make_rec(
                task="T4",
                config_id="cfg-21",
                passed=False,
                f2p_passed=0,
                f2p_total=2,
                regressions=0,
                lint_warnings=0,
                dep_hallucinations=0,
                cost=1.00,
                prompt_tokens=490_000,
                completion_tokens=10_000,
                cache_read_tokens=441_000,
                uncached_input_tokens=49_000,
                lines_added=4,
                lines_deleted=0,
                telemetry_source="native",
                cost_source="pricing_table",
            ),
        ]
        s21 = _aggregate_groups(s21_records)[0]
        self.assertEqual(s21["f2p_passed_total"], 6)
        self.assertEqual(s21["f2p_total"], 10)
        self.assertEqual(s21["f2p_pass_rate_pct"], 60.0)
        self.assertEqual(s21["regression_runs"], 1)
        self.assertEqual(s21["regression_rate_pct"], 25.0)
        self.assertEqual(s21["avg_lines_added"], 10.0)
        self.assertEqual(s21["avg_lines_deleted"], 2.0)
        self.assertEqual(s21["lint_clean_runs"], 3)
        self.assertEqual(s21["lint_clean_rate_pct"], 75.0)
        self.assertEqual(s21["total_lint_warnings"], 3)
        self.assertEqual(s21["total_dep_hallucinations"], 1)
        self.assertEqual(s21["total_cost_usd"], 4.0)
        self.assertEqual(s21["cprt_usd"], 2.0)
        self.assertEqual(s21["total_tokens_all_runs"], 2_000_000)
        self.assertEqual(s21["effective_tokens_per_pass"], 1_000_000)
        self.assertEqual(s21["avg_uncached_input_tokens"], 49_000)
        self.assertEqual(s21["token_in_out_ratio"], 49.0)
        self.assertEqual(s21["avg_cache_hit_pct"], 90.0)
        self.assertEqual(s21["telemetry_sources"], ["native"])
        self.assertEqual(s21["cost_sources"], ["pricing_table"])

        # Spec Scenario 2.2: zero F2P, zero completion tokens, estimated telemetry, zero resolved
        s22_records = [
            _make_rec(
                task="T1",
                config_id="cfg-22",
                passed=False,
                f2p_passed=0,
                f2p_total=0,
                prompt_tokens=1_000,
                completion_tokens=0,
                telemetry_source="estimated",
                cost_source="estimated",
            ),
            _make_rec(
                task="T2",
                config_id="cfg-22",
                passed=False,
                f2p_passed=0,
                f2p_total=0,
                prompt_tokens=2_000,
                completion_tokens=0,
                telemetry_source=" ",
                cost_source="",
            ),
        ]
        s22 = _aggregate_groups(s22_records)[0]
        self.assertIsNone(s22["f2p_pass_rate_pct"])
        self.assertIsNone(s22["token_in_out_ratio"])
        self.assertIsNone(s22["effective_tokens_per_pass"])
        self.assertFalse(s22["cprt_eligible"])
        self.assertEqual(s22["telemetry_sources"], ["estimated", "unknown"])
        self.assertEqual(s22["cost_sources"], ["estimated"])

        # Spec Scenario 2.3: Trajectory, failure modes, and R-7 P50 / P95 / min / max latency
        s23_records = [
            _make_rec(
                task="T1",
                config_id="cfg-23",
                passed=True,
                failure_reason="passed",
                latency=60.0,
                timed_out=False,
                files_inspected=4,
                files_edited=2,
                patch_failures=0,
                self_correction=1.0,
                hook_denials=0,
            ),
            _make_rec(
                task="T2",
                config_id="cfg-23",
                passed=True,
                failure_reason="passed",
                latency=80.0,
                timed_out=False,
                files_inspected=6,
                files_edited=2,
                patch_failures=1,
                self_correction=1.0,
                hook_denials=0,
            ),
            _make_rec(
                task="T3",
                config_id="cfg-23",
                passed=False,
                failure_reason="test_failed",
                latency=100.0,
                timed_out=False,
                files_inspected=8,
                files_edited=4,
                patch_failures=2,
                self_correction=0.5,
                hook_denials=0,
            ),
            _make_rec(
                task="T4",
                config_id="cfg-23",
                passed=False,
                failure_reason="timeout",
                latency=600.0,
                timed_out=True,
                files_inspected=10,
                files_edited=0,
                patch_failures=0,
                self_correction=0.5,
                hook_denials=3,
            ),
        ]
        s23 = _aggregate_groups(s23_records)[0]
        self.assertEqual(s23["p50_latency_sec"], 90.0)
        self.assertEqual(s23["p95_latency_sec"], 525.0)
        self.assertEqual(s23["min_latency_sec"], 60.0)
        self.assertEqual(s23["max_latency_sec"], 600.0)
        self.assertEqual(s23["timeout_rate_pct"], 25.0)
        self.assertEqual(s23["avg_files_inspected"], 7.0)
        self.assertEqual(s23["avg_files_edited"], 2.0)
        self.assertEqual(s23["total_patch_failures"], 3)
        self.assertEqual(s23["avg_self_correction"], 0.75)
        self.assertEqual(s23["total_hook_denials"], 3)

        # Spec Scenario 2.4: n=1 single-run latency percentiles including 0.0s and 42.5s
        for lat in (0.0, 42.5):
            s24 = _aggregate_groups([_make_rec(task="T1", config_id=f"c-{lat}", latency=lat)])[0]
            self.assertEqual(s24["p50_latency_sec"], lat)
            self.assertEqual(s24["p95_latency_sec"], lat)
            self.assertEqual(s24["min_latency_sec"], lat)
            self.assertEqual(s24["max_latency_sec"], lat)


class TestGroup2MarkdownProgressiveDisclosure(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_bench_pd_g2_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_markdown_4tier_section_order_multi_trial_pillars_axes_and_appendix(self) -> None:
        from swe_ai_bench.report import generate_reports

        catalog = {
            "T-PY": {
                "short_id": "T-PY",
                "title": "Fix Discount Rounding",
                "difficulty": "Easy",
                "category": "bugfix",
                "language": "python",
                "summary": "Round to 2 decimals.",
                "files": "src/pricing.py",
                "criteria": "All unit tests pass",
            },
            "T-GO": {
                "short_id": "T-GO",
                "title": "Add Retry Backoff",
                "difficulty": "Hard",
                "category": "feature",
                "language": "go",
                "summary": "Add jittered retry.",
                "files": "pkg/retry.go",
                "criteria": "go test ./...",
            },
        }
        records = [
            # Config A: antigravity + opus-5.5-high (2 trials x 2 tasks = 4 runs, all measured)
            _make_rec(
                task="T-PY",
                tool="antigravity",
                model="opus-5.5-high",
                config_id="agy-opus",
                label="AGY Opus",
                trial_index=1,
                passed=True,
                f2p_passed=3,
                f2p_total=3,
                regressions=0,
                lint_warnings=0,
                dep_hallucinations=0,
                latency=60.0,
                prompt_tokens=490_000,
                completion_tokens=10_000,
                cache_read_tokens=441_000,
                uncached_input_tokens=49_000,
                cost=1.00,
                files_inspected=4,
                files_edited=2,
                patch_failures=0,
                self_correction=1.0,
                hook_denials=0,
                lines_added=20,
                lines_deleted=4,
            ),
            _make_rec(
                task="T-PY",
                tool="antigravity",
                model="opus-5.5-high",
                config_id="agy-opus",
                label="AGY Opus",
                trial_index=2,
                passed=True,
                f2p_passed=2,
                f2p_total=2,
                regressions=0,
                lint_warnings=0,
                dep_hallucinations=0,
                latency=80.0,
                prompt_tokens=490_000,
                completion_tokens=10_000,
                cache_read_tokens=441_000,
                uncached_input_tokens=49_000,
                cost=1.00,
                files_inspected=6,
                files_edited=2,
                patch_failures=1,
                self_correction=1.0,
                hook_denials=0,
                lines_added=10,
                lines_deleted=2,
            ),
            _make_rec(
                task="T-GO",
                tool="antigravity",
                model="opus-5.5-high",
                config_id="agy-opus",
                label="AGY Opus",
                trial_index=1,
                passed=False,
                failure_reason="test_failed",
                f2p_passed=1,
                f2p_total=3,
                regressions=2,
                lint_warnings=3,
                dep_hallucinations=1,
                latency=100.0,
                prompt_tokens=490_000,
                completion_tokens=10_000,
                cache_read_tokens=441_000,
                uncached_input_tokens=49_000,
                cost=1.00,
                files_inspected=8,
                files_edited=4,
                patch_failures=2,
                self_correction=0.5,
                hook_denials=0,
                lines_added=6,
                lines_deleted=2,
            ),
            _make_rec(
                task="T-GO",
                tool="antigravity",
                model="opus-5.5-high",
                config_id="agy-opus",
                label="AGY Opus",
                trial_index=2,
                passed=False,
                failure_reason="timeout",
                timed_out=True,
                f2p_passed=0,
                f2p_total=2,
                regressions=0,
                lint_warnings=0,
                dep_hallucinations=0,
                latency=600.0,
                prompt_tokens=490_000,
                completion_tokens=10_000,
                cache_read_tokens=441_000,
                uncached_input_tokens=49_000,
                cost=1.00,
                files_inspected=10,
                files_edited=0,
                patch_failures=0,
                self_correction=0.5,
                hook_denials=3,
                lines_added=4,
                lines_deleted=0,
            ),
            # Config B: claude-code + claude-opus-5-5 with estimated telemetry & 0 F2P / 0 completion on 1 run
            _make_rec(
                task="T-PY",
                tool="claude-code",
                model="claude-opus-5-5",
                config_id="cc-opus-est",
                label="CC Opus Est",
                trial_index=1,
                passed=True,
                f2p_passed=0,
                f2p_total=0,
                latency=42.5,
                prompt_tokens=50_000,
                completion_tokens=0,
                cache_read_tokens=25_000,
                cost=0.50,
                telemetry_source="estimated",
                cost_source="estimated",
                churn=1.0,
            ),
        ]

        paths = generate_reports(records, self.tmp_dir / "md_full", task_catalog=catalog)
        md = paths["markdown"].read_text(encoding="utf-8")

        # Exact 4-Tier progressive disclosure heading sequence
        ordered_headings = [
            "## 1. Executive Verdict",
            "### 1.1 Executive Leaderboard",
            "### 1.2 Normalized Sub-Score Breakdown",
            "## 2. Four-Pillar Breakdown",
            "### 2.1 Outcome & Code Quality",
            "### 2.2 Cost & Token Efficiency",
            "### 2.3 Agentic Trajectory & Navigation",
            "### 2.4 Latency & Wall-Clock Speed",
            "## 3. Cross-Axis Comparisons & Stratified Slices",
            "### 3.1 Axis 1: Model-vs-Model (Same Tool)",
            "### 3.2 Axis 2: Cross-Tool (Same Model)",
            "### 3.3 Stratified Breakdown",
            "## 4. Granular Details & Appendix",
            "### 4.1 Per-Task Run Matrix",
            "### 4.2 Benchmark Task Catalog",
            "### 4.3 Metric Formulas & Field Mapping",
        ]
        positions = [md.find(h) for h in ordered_headings]
        for h, pos in zip(ordered_headings, positions):
            self.assertNotEqual(pos, -1, f"Missing heading: {h}")
        self.assertEqual(positions, sorted(positions), "Headings out of strict 4-Tier order")

        # Header strip preserves Total Runs & Distinct Configurations + scope/languages/timeouts
        self.assertIn("**Total Runs Executed**: `5` | **Distinct Configurations**: `2`", md)
        self.assertIn("5 Runs (2 Tasks · 2 Configs · up to 2 Trial(s))", md)
        self.assertIn("`go`", md)
        self.assertIn("`python`", md)
        self.assertIn("1 Timeout(s)", md)

        # Tier 1.1 multi-trial 9th column & Tier 1.2 N/A (est.)
        sec11 = md.split("### 1.1 Executive Leaderboard")[1].split("### 1.2")[0]
        self.assertIn("| pass@k / pass^k |", sec11)
        self.assertIn("90.0s / 525.0s (1 ⏱️)", sec11)
        self.assertIn("$2.0000", sec11)
        self.assertIn("$0.5000 (est.)", sec11)
        self.assertIn("⭐ Pareto", sec11)
        sec12 = md.split("### 1.2 Normalized Sub-Score Breakdown")[1].split("## 2.")[0]
        self.assertIn("`N/A (est.)`", sec12)
        self.assertNotIn("⏱️", sec12)
        self.assertNotIn("regressions", sec12)

        # Tier 2.1 Outcome & Code Quality
        sec21 = md.split("### 2.1 Outcome & Code Quality")[1].split("### 2.2")[0]
        self.assertIn("60.0% (6/10)", sec21)
        self.assertIn("25.0% (1/4 · 2 P2P)", sec21)
        self.assertIn("75.0% (3w)", sec21)
        self.assertIn("+10.0 / -2.0", sec21)
        self.assertIn("--lint-cmd", sec21)
        self.assertIn("| - |", sec21)  # CC Opus Est f2p_total=0

        # Tier 2.2 Cost & Token Efficiency
        sec22 = md.split("### 2.2 Cost & Token Efficiency")[1].split("### 2.3")[0]
        self.assertIn("$2.0000", sec22)
        self.assertIn("$1.0000", sec22)
        self.assertIn("1.00M", sec22)
        self.assertIn("50.0k (est.)", sec22)
        self.assertIn("49.0:1", sec22)
        self.assertIn("90.0%", sec22)
        self.assertIn("49.0k uncached", sec22)
        self.assertIn("native / pricing_table", sec22)
        self.assertIn("| N/A |", sec22)  # completion_tokens=0 ratio

        # Tier 2.3 Trajectory & 9-State Failure Modes
        sec23 = md.split("### 2.3 Agentic Trajectory & Navigation")[1].split("### 2.4")[0]
        self.assertIn("7.0 / 2.0", sec23)
        self.assertIn("0.75", sec23)
        self.assertIn("passed:2, test_failed:1, timeout:1", sec23)

        # Tier 2.4 Latency & Wall-Clock Speed
        sec24 = md.split("### 2.4 Latency & Wall-Clock Speed")[1].split("## 3.")[0]
        self.assertIn("90.0s", sec24)
        self.assertIn("525.0s", sec24)
        self.assertIn("70.0s", sec24)  # Resolved mean of [60, 80]
        self.assertIn("210.0s", sec24)  # All-runs mean of [60, 80, 100, 600]
        self.assertIn("1 (25.0%)", sec24)

        # Tier 3 Cross-Axis & Stratified
        sec3 = md.split("## 3. Cross-Axis Comparisons & Stratified Slices")[1].split("## 4.")[0]
        self.assertIn("Foundation Model: `claude-opus-5-5`", sec3)
        self.assertIn("By Difficulty", sec3)
        self.assertIn("By Category", sec3)
        self.assertIn("By Language", sec3)

        # Tier 4.1 Run Matrix, 4.2 Task Catalog, 4.3 Metric Formulas (forbidden literals absent)
        sec41 = md.split("### 4.1 Per-Task Run Matrix")[1].split("### 4.2")[0]
        self.assertIn("timeout (3 hook denials)", sec41)
        self.assertIn("| F2P |", sec41)
        self.assertIn("| Reg |", sec41)
        sec43 = md.split("### 4.3 Metric Formulas & Field Mapping")[1]
        self.assertIn("R-7", sec43)
        self.assertIn("verification_error", sec43)
        self.assertIn("--lint-cmd", sec43)
        for forbidden in ("Lowest CPRT", "Cost ROI", "🏆 #1 Speed &amp; Eng", "💎 #1 Pure Accuracy &amp; Quality"):
            self.assertNotIn(forbidden, sec43)

    def test_markdown_empty_zero_resolved_all_env_error_escaping_and_legacy_jsonl(self) -> None:
        from swe_ai_bench.report import generate_reports, load_records_from_jsonl

        # 1. Empty records
        p_empty = generate_reports([], self.tmp_dir / "md_empty")
        md_empty = p_empty["markdown"].read_text(encoding="utf-8")
        self.assertIn("## 1. Executive Verdict", md_empty)
        self.assertIn("**Total Runs Executed**: `0` | **Distinct Configurations**: `0`", md_empty)

        # 2. All verification_error records
        env_recs = [
            _make_rec(task="T1", config_id="env-1", passed=False, failure_reason="verification_error"),
            _make_rec(task="T2", config_id="env-2", passed=False, failure_reason="verification_error"),
        ]
        p_env = generate_reports(env_recs, self.tmp_dir / "md_env")
        md_env = p_env["markdown"].read_text(encoding="utf-8")
        self.assertIn(
            "Excluded from scoring: 2 run(s) with verification_error (environment failure, re-run to retry).",
            md_env,
        )
        self.assertIn("**Total Runs Executed**: `2` | **Distinct Configurations**: `0`", md_env)
        t1_to_t3 = md_env.split("## 1. Executive Verdict")[1].split("## 4.")[0]
        self.assertNotIn("env-1", t1_to_t3)
        t41 = md_env.split("### 4.1 Per-Task Run Matrix")[1].split("### 4.2")[0]
        self.assertIn("env-1", t41)
        self.assertIn("env-2", t41)

        # 3. Zero-resolved cohort: N/A for CPRT, Effective Tokens/Pass, Resolved Mean, sub-scores
        zero_recs = [
            _make_rec(task="T1", config_id="z1", passed=False, failure_reason="test_failed", latency=15.0),
        ]
        p_zero = generate_reports(zero_recs, self.tmp_dir / "md_zero")
        md_zero = p_zero["markdown"].read_text(encoding="utf-8")
        self.assertIn("No configuration resolved any task", md_zero)
        sec12 = md_zero.split("### 1.2 Normalized Sub-Score Breakdown")[1].split("## 2.")[0]
        self.assertIn("`N/A`", sec12)
        sec22 = md_zero.split("### 2.2 Cost & Token Efficiency")[1].split("### 2.3")[0]
        self.assertIn("| N/A |", sec22)
        sec24 = md_zero.split("### 2.4 Latency & Wall-Clock Speed")[1].split("## 3.")[0]
        self.assertIn("| N/A |", sec24)

        # 4. Pipe & newline escaping across all Markdown tables (zero split rows)
        tricky_cat = {
            "T|1\nX": {
                "short_id": "T|1",
                "title": "A | B\nC",
                "difficulty": "Hard | Special",
                "category": "bug|fix",
                "language": "py|go",
                "summary": "Sum | 1\n2",
                "files": "a.py | b.py",
                "criteria": "Gate | 1\n2",
            }
        }
        tricky_rec = _make_rec(
            task="T|1\nX",
            tool="tool|a\nb",
            model="mod|1\n2",
            config_id="cfg|1\n2",
            label="Lbl | 1\n2",
            passed=True,
        )
        p_tricky = generate_reports([tricky_rec], self.tmp_dir / "md_tricky", task_catalog=tricky_cat)
        md_tricky = p_tricky["markdown"].read_text(encoding="utf-8")
        for line in md_tricky.splitlines():
            if line.startswith("|"):
                self.assertTrue(line.endswith("|"), f"Broken Markdown table row: {line!r}")

        # 5. Legacy results.jsonl round-trip (missing optional fields)
        legacy_jsonl = self.tmp_dir / "legacy.jsonl"
        legacy_payload = {
            "benchmark_run_id": "legacy-run-1",
            "timestamp": "2026-10-01T00:00:00Z",
            "meta": {
                "repo_path": "/tmp/repo",
                "base_commit": "abc",
                "task": "LEGACY-1",
                "tool": "antigravity",
                "model": "opus-5.5-high",
            },
            "correctness": {
                "pass_at_1": True,
                "tests_passed": 3,
                "tests_failed": 0,
                "regression_delta": 0,
                "verification_exit_code": 0,
            },
            "efficiency": {
                "total_turns": 4,
                "patch_application_failures": 0,
                "files_inspected": 3,
                "files_edited": 1,
                "file_relevance_precision": 0.9,
                "error_self_correction_ratio": 1.0,
            },
            "economics": {
                "prompt_tokens": 12_000,
                "completion_tokens": 400,
                "token_in_out_ratio": 30.0,
                "wall_clock_seconds": 35.0,
                "timed_out": False,
                "estimated_cost_usd": 0.08,
            },
            "hygiene": {
                "lines_added": 5,
                "lines_deleted": 2,
                "ground_truth_lines_changed": 7,
                "diff_churn_score": 1.0,
                "dependency_hallucination_count": 0,
                "new_linter_warnings": 0,
            },
        }
        legacy_jsonl.write_text(json.dumps(legacy_payload) + "\n", encoding="utf-8")
        loaded = load_records_from_jsonl(legacy_jsonl)
        p_leg = generate_reports(loaded, self.tmp_dir / "md_legacy")
        md_leg = p_leg["markdown"].read_text(encoding="utf-8")
        self.assertIn("## 1. Executive Verdict", md_leg)
        self.assertIn("## 4. Granular Details & Appendix", md_leg)
        self.assertIn("LEGACY-1", md_leg)


class TestGroup3HtmlProgressiveDisclosure(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_bench_pd_g3_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_render_failure_bars_html_scorable_100pct_escaping_and_empty(self) -> None:
        from swe_ai_bench.report import _render_failure_bars_html

        self.assertIn("-", _render_failure_bars_html({}, 0))
        self.assertIn("-", _render_failure_bars_html({"verification_error": 2}, 2))

        # Mixed dict including verification_error: verification_error excluded; scorable widths sum to 100%
        bar_html = _render_failure_bars_html(
            {"passed": 2, "test_failed": 1, "timeout": 1, "verification_error": 5, "<bad>": 0},
            total_runs=9,
        )
        self.assertNotIn("verification_error", bar_html)
        widths = [float(m) for m in re.findall(r"width:([0-9.]+)%", bar_html)]
        self.assertEqual(len(widths), 3)
        self.assertAlmostEqual(sum(widths), 100.0, places=1)
        self.assertIn("passed: 2/4 (50.0%)", bar_html)
        self.assertIn("test_failed: 1/4 (25.0%)", bar_html)
        self.assertIn("timeout: 1/4 (25.0%)", bar_html)

        # Escaping unknown failure state containing XSS
        xss_bar = _render_failure_bars_html({'<img src="x">': 1}, total_runs=1)
        self.assertNotIn('<img src="x">', xss_bar)
        self.assertIn("&lt;img src=&quot;x&quot;&gt;", xss_bar)

    def test_render_latency_strip_html_zero_scale_single_run_and_bounds(self) -> None:
        from swe_ai_bench.report import _render_latency_strip_html

        # scale_max == 0.0 -> zero division-by-zero, all offsets 0.0%
        zero_html = _render_latency_strip_html(
            {
                "min_latency_sec": 0.0,
                "p50_latency_sec": 0.0,
                "avg_latency_sec": 0.0,
                "p95_latency_sec": 0.0,
                "max_latency_sec": 0.0,
            },
            scale_max=0.0,
        )
        self.assertIn("left:0.00%;width:0.00%;", zero_html)

        # n=1 single run at max -> p50/mean/p95 clamped to <= 99.5% and span in [0, 100]
        single_html = _render_latency_strip_html(
            {
                "min_latency_sec": 42.5,
                "p50_latency_sec": 42.5,
                "avg_latency_sec": 42.5,
                "p95_latency_sec": 42.5,
                "max_latency_sec": 42.5,
            },
            scale_max=42.5,
        )
        self.assertIn("Min 42.5s", single_html)
        for pct in (float(m) for m in re.findall(r"(?:left|width):([0-9.]+)%", single_html)):
            self.assertGreaterEqual(pct, 0.0)
            self.assertLessEqual(pct, 100.0)
        mark_lefts = [
            float(m) for m in re.findall(r'class="lat-mark [^"]+" style="left:([0-9.]+)%;"', single_html)
        ]
        self.assertEqual(len(mark_lefts), 3)
        for ml in mark_lefts:
            self.assertLessEqual(ml, 99.5)

        # Spread case: [60, 80, 100, 600] -> left=10%, right=87.5%, span=77.5%
        spread_html = _render_latency_strip_html(
            {
                "min_latency_sec": 60.0,
                "p50_latency_sec": 90.0,
                "avg_latency_sec": 210.0,
                "p95_latency_sec": 525.0,
                "max_latency_sec": 600.0,
            },
            scale_max=600.0,
        )
        self.assertIn("left:10.00%;width:77.50%;", spread_html)
        self.assertIn("P50 90.0s", spread_html)
        self.assertIn("P95 525.0s", spread_html)

    def test_html_4tier_structure_controls_appendices_and_sentinel_safety(self) -> None:
        from swe_ai_bench.report import generate_reports

        catalog = {
            "T-PY": {
                "short_id": "T-PY",
                "title": "Fix Pricing",
                "difficulty": "Standard",
                "category": "bugfix",
                "language": "python",
                "summary": "Fix rounding.",
                "files": "src/pricing.py",
                "criteria": "pytest passes",
            },
            "T-GO": {
                "short_id": "T-GO",
                "title": "Fix Retrier",
                "difficulty": "Hard",
                "category": "feature",
                "language": "go",
                "summary": "Add backoff.",
                "files": "pkg/retry.go",
                "criteria": "go test passes",
            },
        }
        # Include a real config_id named "all" to test filter dropdown sentinel collision safety!
        records = [
            _make_rec(
                task="T-PY",
                tool="antigravity",
                model="opus-5.5-high",
                config_id="all",
                label="AGY Opus All",
                trial_index=1,
                passed=True,
                latency=12.0,
                cost=0.10,
                prompt_tokens=120_000,
                completion_tokens=2_000,
                cache_read_tokens=108_000,
                churn=1.0,
            ),
            _make_rec(
                task="T-PY",
                tool="antigravity",
                model="opus-5.5-high",
                config_id="all",
                label="AGY Opus All",
                trial_index=2,
                passed=True,
                latency=16.0,
                cost=0.10,
                prompt_tokens=120_000,
                completion_tokens=2_000,
                cache_read_tokens=108_000,
                churn=1.0,
            ),
            _make_rec(
                task="T-GO",
                tool="claude-code",
                model="claude-opus-5-5",
                config_id="cc-est",
                label="CC Opus Est",
                trial_index=1,
                passed=True,
                latency=300.1,
                timed_out=True,
                cost=0.05,
                prompt_tokens=50_000,
                completion_tokens=1_000,
                cache_read_tokens=25_000,
                telemetry_source="estimated",
                cost_source="estimated",
                churn=2.0,
                regressions=2,
                lint_warnings=1,
            ),
            _make_rec(
                task="T-GO",
                tool="codex",
                model="gpt-5.2",
                config_id="codex-env",
                label="Codex EnvFail",
                trial_index=1,
                passed=False,
                failure_reason="verification_error",
                latency=5.0,
                cost=0.0,
            ),
        ]

        paths = generate_reports(records, self.tmp_dir / "html_full", task_catalog=catalog)
        html_text = paths["html"].read_text(encoding="utf-8")

        # 1. Offline & safe JS invariants (zero external CDN URLs, zero innerHTML, zero eval)
        self.assertNotIn("http://", html_text)
        self.assertNotIn("https://", html_text)
        self.assertNotIn("innerHTML", html_text)
        self.assertNotIn("eval(", html_text)
        self.assertIn(".diff-standard {", html_text)

        # 2. Sticky jump navigation linking #tier-1 .. #tier-4 & section ordering
        self.assertIn('<nav class="tier-nav"', html_text)
        for tid in ("#tier-1", "#tier-2", "#tier-3", "#tier-4"):
            self.assertIn(f'href="{tid}"', html_text)
        sec_positions = [html_text.find(f'id="tier-{i}"') for i in (1, 2, 3, 4)]
        self.assertTrue(all(p != -1 for p in sec_positions))
        self.assertEqual(sec_positions, sorted(sec_positions))

        # 3. Exact winner badge counts (1 each, inside #exec-table only) & no Cost ROI
        self.assertEqual(html_text.count("🏆 #1 Speed &amp; Eng"), 1)
        self.assertEqual(html_text.count("💎 #1 Pure Accuracy &amp; Quality"), 1)
        self.assertIn("💰 Lowest CPRT ($0.1000/Pass)", html_text)  # cc-est is estimated, so excluded
        self.assertNotIn("Cost ROI", html_text)

        # 4. #exec-table 8 columns, data-* attributes, sortExec toggle, multi-trial sub-line
        self.assertIn('id="exec-table"', html_text)
        self.assertIn("sortExec('a1', this)", html_text)
        self.assertIn("sortExec('a2', this)", html_text)
        exec_block = html_text.split('id="exec-table"')[1].split("</table>")[0]
        self.assertEqual(len(re.findall(r"<th\b", exec_block)), 8)
        for attr in ("data-a1=", "data-a2=", "data-pass=", "data-lat=", "data-cfg="):
            self.assertIn(attr, exec_block)
        self.assertIn("p@k ", exec_block)
        self.assertIn("p^k ", exec_block)

        # 5. Hero visuals: Pareto SVG + 6-Dimension bars with N/A (est.)
        self.assertIn("<svg", html_text)
        self.assertIn("N/A (est.)", html_text)

        # 6. Tier 2 Pillars: --lint-cmd footnote, exact token title hover, fail-bar, lat-strip
        tier2 = html_text.split('id="tier-2"')[1].split('id="tier-3"')[0]
        self.assertIn("--lint-cmd", tier2)
        self.assertIn('title="122,000 tokens"', tier2)
        self.assertIn('class="fail-bar"', tier2)
        self.assertIn('class="lat-strip"', tier2)

        # 7. Tier 3 Axis 1, Axis 2, Stratified 3-col grid + forensic token hover tooltip
        tier3 = html_text.split('id="tier-3"')[1].split('id="tier-4"')[0]
        self.assertIn("Axis 1: Model-vs-Model (Same Tool)", tier3)
        self.assertIn("Axis 2: Cross-Tool (Same Model)", tier3)
        self.assertIn("Foundation Model: <code>claude-opus-5-5</code>", tier3)
        self.assertIn('title="122,000 tokens"', tier3)
        self.assertIn('class="strat-grid"', tier3)
        self.assertIn("By Difficulty", tier3)
        self.assertIn("By Category", tier3)
        self.assertIn("By Language", tier3)

        # 8. Tier 4.1 filters (including config_id="all" sentinel safety & verification_error option)
        tier4 = html_text.split('id="tier-4"')[1]
        self.assertIn('id="flt-cfg"', tier4)
        self.assertIn('<option value="" data-all="1">All Configs</option>', tier4)
        self.assertIn('<option value="all">', tier4)
        self.assertIn('id="flt-status"', tier4)
        self.assertIn('<option value="" data-all="1">All Outcomes</option>', tier4)
        self.assertIn('<option value="verification_error">', tier4)
        self.assertIn('id="runs-count"', tier4)
        self.assertIn('id="runs-table"', tier4)
        self.assertIn("filterRuns()", tier4)
        self.assertIn("selectedIndex === 0", html_text)
        runs_block = tier4.split('id="runs-table"')[1].split("</table>")[0]
        for attr in ("data-cfg=", "data-status=", "data-timeout=", "data-reason="):
            self.assertIn(attr, runs_block)

        # 9. Three collapsed <details> appendices (no open attribute), preserving <strong>300.1s ⏱️</strong>
        details_tags = re.findall(r"<details\b[^>]*>", tier4)
        self.assertEqual(len(details_tags), 3)
        for tag in details_tags:
            self.assertNotIn("open", tag.lower())
        self.assertIn("4.2 Per-Task Latency &amp; Token Footprint", tier4)
        self.assertIn("<strong>300.1s ⏱️</strong>", tier4)
        self.assertIn("4.3 Benchmark Task Catalog", tier4)
        self.assertIn("4.4 Metric Formulas &amp; Field Mapping", tier4)
        appendix_44 = tier4.split("4.4 Metric Formulas &amp; Field Mapping")[1].split("</details>")[0]
        for forbidden in ("Lowest CPRT", "Cost ROI", "🏆 #1 Speed &amp; Eng", "💎 #1 Pure Accuracy &amp; Quality"):
            self.assertNotIn(forbidden, appendix_44)

    def test_html_zero_resolved_empty_and_comprehensive_xss_escaping(self) -> None:
        from swe_ai_bench.report import generate_reports

        # 1. Empty records renders cleanly without crashing
        p_empty = generate_reports([], self.tmp_dir / "html_empty")
        empty_html = p_empty["html"].read_text(encoding="utf-8")
        self.assertIn("<!DOCTYPE html>", empty_html)
        self.assertIn('id="tier-1"', empty_html)
        self.assertNotIn("🏆 #1 Speed &amp; Eng", empty_html)
        self.assertNotIn("💎 #1 Pure Accuracy &amp; Quality", empty_html)
        self.assertNotIn("Lowest CPRT", empty_html)
        self.assertNotIn('<option value="verification_error">', empty_html)

        # 2. Zero-resolved cohort: neutral banner, 0 winner badges, 0 Lowest CPRT, Contender present
        zero_recs = [
            _make_rec(task="T1", config_id="z1", passed=False, failure_reason="test_failed", latency=10.0),
            _make_rec(task="T1", config_id="z2", passed=False, failure_reason="timeout", timed_out=True, latency=30.0),
        ]
        p_zero = generate_reports(zero_recs, self.tmp_dir / "html_zero")
        z_html = p_zero["html"].read_text(encoding="utf-8")
        self.assertIn("No configuration resolved any task", z_html)
        self.assertNotIn("🏆 #1 Speed &amp; Eng", z_html)
        self.assertNotIn("💎 #1 Pure Accuracy &amp; Quality", z_html)
        self.assertNotIn("Lowest CPRT", z_html)
        self.assertIn("⚖️ Contender", z_html)

        # 3. Comprehensive XSS escaping across text, tooltips, SVG titles, <option>, data-* attributes
        payload = '<script>alert(1)</script>"\' | \n'
        xss_cat = {
            payload: {
                "short_id": payload,
                "title": payload,
                "difficulty": payload,
                "category": payload,
                "language": payload,
                "summary": payload,
                "files": payload,
                "criteria": payload,
            }
        }
        xss_rec = _make_rec(
            task=payload,
            tool=payload,
            model=payload,
            config_id=payload,
            label=payload,
            canonical_model=payload,
            passed=True,
            failure_reason=payload,
            telemetry_source=payload,
            cost_source=payload,
        )
        p_xss = generate_reports([xss_rec], self.tmp_dir / "html_xss", task_catalog=xss_cat)
        xss_html = p_xss["html"].read_text(encoding="utf-8")
        self.assertNotIn("<script>alert(1)</script>", xss_html)
        self.assertIn(html_lib.escape("<script>alert(1)</script>", quote=True), xss_html)
        # Ensure data-cfg and <option value=...> properly escaped double quotes
        self.assertIn('data-cfg="&lt;script&gt;alert(1)&lt;/script&gt;&quot;&#x27;', xss_html)
        self.assertIn('<option value="&lt;script&gt;alert(1)&lt;/script&gt;&quot;&#x27;', xss_html)

    def test_angle2_winner_tie_breaking_matches_js_sort_exec_in_md_and_html(self) -> None:
        from swe_ai_bench.report import _aggregate_groups, generate_reports

        # Both configs achieve quality_score = 100.0 (100% pass, 1.0x churn, 0 reg, 0 lint).
        # cfg-slow-high-prec has higher Angle 1 composite_score (better precision & fewer tokens)
        # while cfg-fast-low-prec has lower avg_latency_sec (10.0s vs 50.0s).
        # JS sortExec('a2') breaks ties by (-pass_rate_pct, +avg_latency_sec, +config_id), so
        # cfg-fast-low-prec MUST be crowned Angle 2 winner in BOTH Markdown and HTML.
        records = [
            _make_rec(
                task="T1",
                tool="antigravity",
                model="opus-5.5-high",
                config_id="cfg-slow-high-prec",
                label="Slow High Prec",
                passed=True,
                latency=50.0,
                precision=1.0,
                prompt_tokens=10_000,
                completion_tokens=200,
                churn=1.0,
                regressions=0,
                lint_warnings=0,
            ),
            _make_rec(
                task="T1",
                tool="antigravity",
                model="gemini-4-neon",
                config_id="cfg-fast-low-prec",
                label="Fast Low Prec",
                passed=True,
                latency=10.0,
                precision=0.05,
                prompt_tokens=500_000,
                completion_tokens=10_000,
                churn=1.0,
                regressions=0,
                lint_warnings=0,
            ),
        ]
        by_cid = {s["config_id"]: s for s in _aggregate_groups(records)}
        self.assertEqual(by_cid["cfg-slow-high-prec"]["quality_score"], 100.0)
        self.assertEqual(by_cid["cfg-fast-low-prec"]["quality_score"], 100.0)
        self.assertGreater(
            by_cid["cfg-slow-high-prec"]["composite_score"],
            by_cid["cfg-fast-low-prec"]["composite_score"],
        )

        paths = generate_reports(records, self.tmp_dir / "a2_tie")
        md_text = paths["markdown"].read_text(encoding="utf-8")
        html_text = paths["html"].read_text(encoding="utf-8")

        # Markdown Angle 1 winner is Slow High Prec; Angle 2 winner is Fast Low Prec
        a1_line = [ln for ln in md_text.splitlines() if "Engineering & Speed Winner" in ln][0]
        a2_line = [ln for ln in md_text.splitlines() if "Pure Accuracy + Code Quality Winner" in ln][0]
        self.assertIn("Slow High Prec", a1_line)
        self.assertIn("Fast Low Prec", a2_line)

        # HTML Angle 2 Winner Card AND #exec-table 💎 badge belong to Fast Low Prec
        self.assertIn("Pure Accuracy + Code Quality Winner: <code>Fast Low Prec</code>", html_text)
        exec_block = html_text.split('id="exec-table"')[1].split("</table>")[0]
        fast_row = [tr for tr in exec_block.split("<tr ") if 'data-cfg="cfg-fast-low-prec"' in tr][0]
        slow_row = [tr for tr in exec_block.split("<tr ") if 'data-cfg="cfg-slow-high-prec"' in tr][0]
        self.assertIn("💎 #1 Pure Accuracy &amp; Quality", fast_row)
        self.assertNotIn("💎 #1 Pure Accuracy &amp; Quality", slow_row)
        self.assertIn("🏆 #1 Speed &amp; Eng", slow_row)


class TestGroup4V16DiagnosticsDisclosure(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_bench_pd_v16_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_v16_diagnostics_verified_timeout_thinking_cw_context_tool_mix_and_legacy_fallback(self) -> None:
        from swe_ai_bench.report import _aggregate_groups, generate_reports

        v16_passed = BenchmarkRunRecord(
            benchmark_run_id="cfg-v16-T1-t1",
            timestamp="2026-12-12T00:00:00Z",
            meta=RunMeta(
                repo_path="/tmp/repo",
                base_commit="abc",
                task="T1",
                tool="antigravity",
                model="opus-5.5-high",
                config_id="cfg-v16",
                label="AGY Opus v16",
                trial_index=1,
            ),
            correctness=CorrectnessMetrics(
                pass_at_1=True,
                tests_passed=4,
                tests_failed=0,
                regression_delta=0,
                verification_exit_code=0,
                failure_reason="passed",
                fail_to_pass_passed=2,
                fail_to_pass_total=2,
            ),
            efficiency=EfficiencyMetrics(
                total_turns=4,
                patch_application_failures=0,
                files_inspected=5,
                files_edited=2,
                file_relevance_precision=0.8,
                error_self_correction_ratio=1.0,
                hook_denials=0,
                tool_calls_read=6,
                tool_calls_edit=2,
                tool_calls_bash=4,
                tool_calls_other=1,
            ),
            economics=EconomicsMetrics(
                prompt_tokens=100_000,
                completion_tokens=4_000,
                token_in_out_ratio=25.0,
                wall_clock_seconds=45.0,
                timed_out=False,
                estimated_cost_usd=0.30,
                uncached_input_tokens=20_000,
                cache_read_tokens=80_000,
                cache_creation_tokens=0,
                cache_hit_rate=0.8,
                telemetry_source="transcript",
                cost_source="pricing_table",
                thinking_tokens=2_000,
                turn1_prompt_tokens=18_000,
                peak_prompt_tokens=64_000,
                cache_write_unmeasured=True,
                estimated_cache_write_tokens=15_000,
            ),
            hygiene=HygieneMetrics(
                lines_added=10,
                lines_deleted=2,
                ground_truth_lines_changed=12,
                diff_churn_score=1.0,
                dependency_hallucination_count=0,
                new_linter_warnings=0,
            ),
        )
        v16_timeout_verified = BenchmarkRunRecord(
            benchmark_run_id="cfg-v16-T2-t1",
            timestamp="2026-12-12T00:00:00Z",
            meta=RunMeta(
                repo_path="/tmp/repo",
                base_commit="abc",
                task="T2",
                tool="antigravity",
                model="opus-5.5-high",
                config_id="cfg-v16",
                label="AGY Opus v16",
                trial_index=1,
            ),
            correctness=CorrectnessMetrics(
                pass_at_1=False,
                tests_passed=4,
                tests_failed=0,
                regression_delta=0,
                verification_exit_code=0,
                failure_reason="timeout",
                fail_to_pass_passed=2,
                fail_to_pass_total=2,
            ),
            efficiency=EfficiencyMetrics(
                total_turns=6,
                patch_application_failures=0,
                files_inspected=5,
                files_edited=2,
                file_relevance_precision=0.8,
                error_self_correction_ratio=1.0,
                hook_denials=0,
                tool_calls_read=8,
                tool_calls_edit=4,
                tool_calls_bash=2,
                tool_calls_other=0,
            ),
            economics=EconomicsMetrics(
                prompt_tokens=100_000,
                completion_tokens=4_000,
                token_in_out_ratio=25.0,
                wall_clock_seconds=300.0,
                timed_out=True,
                estimated_cost_usd=0.30,
                uncached_input_tokens=20_000,
                cache_read_tokens=80_000,
                cache_creation_tokens=0,
                cache_hit_rate=0.8,
                telemetry_source="transcript",
                cost_source="pricing_table",
                thinking_tokens=2_000,
                turn1_prompt_tokens=20_000,
                peak_prompt_tokens=72_000,
                cache_write_unmeasured=True,
                estimated_cache_write_tokens=20_000,
            ),
            hygiene=HygieneMetrics(
                lines_added=10,
                lines_deleted=2,
                ground_truth_lines_changed=12,
                diff_churn_score=1.0,
                dependency_hallucination_count=0,
                new_linter_warnings=0,
            ),
        )
        legacy_rec = _make_rec(
            task="T1",
            tool="codex",
            model="gpt-5.2",
            config_id="cfg-legacy",
            label="Legacy Codex",
            passed=True,
        )

        summaries = {s["config_id"]: s for s in _aggregate_groups([v16_passed, v16_timeout_verified, legacy_rec])}
        s_v16 = summaries["cfg-v16"]
        self.assertEqual(s_v16["resolved"], 1)
        self.assertEqual(s_v16["pass_rate_pct"], 50.0)
        self.assertEqual(s_v16["verified_patch_on_timeout_runs"], 1)
        self.assertEqual(s_v16["avg_thinking_tokens"], 2_000)
        self.assertEqual(s_v16["avg_turn1_prompt_tokens"], 19_000)
        self.assertEqual(s_v16["avg_peak_prompt_tokens"], 68_000)
        self.assertTrue(s_v16["has_context_metrics"])
        self.assertTrue(s_v16["has_tool_mix_metrics"])
        self.assertEqual(s_v16["avg_tool_reads"], 7.0)
        self.assertEqual(s_v16["avg_tool_edits"], 3.0)
        self.assertEqual(s_v16["avg_tool_bash"], 3.0)
        self.assertEqual(s_v16["cache_write_unmeasured_runs"], 2)
        self.assertEqual(s_v16["total_estimated_cache_write_tokens"], 35_000)

        s_leg = summaries["cfg-legacy"]
        self.assertEqual(s_leg["verified_patch_on_timeout_runs"], 0)
        self.assertFalse(s_leg["has_context_metrics"])
        self.assertFalse(s_leg["has_tool_mix_metrics"])

        paths = generate_reports([v16_passed, v16_timeout_verified, legacy_rec], self.tmp_dir / "diag_out")
        md = paths["markdown"].read_text(encoding="utf-8")
        html_text = paths["html"].read_text(encoding="utf-8")

        # Tier 1 keeps strict 8 columns and strict Pass@1
        exec_block = html_text.split('id="exec-table"')[1].split("</table>")[0]
        self.assertEqual(len(re.findall(r"<th\b", exec_block)), 8)

        # Tier 2.1 (+1 verified on timeout)
        md_21 = md.split("### 2.1 Outcome & Code Quality")[1].split("### 2.2")[0]
        self.assertIn("(+1 verified on timeout)", md_21)
        self.assertIn("**50.0%** (1/2)", md_21)

        # Tier 2.2 thinking split + CW unmeasured warning
        md_22 = md.split("### 2.2 Cost & Token Efficiency")[1].split("### 2.3")[0]
        self.assertIn("(think 2.0k)", md_22)
        self.assertIn("⚠ CW unmeasured", md_22)
        self.assertIn("35.0k", md_22)

        # Tier 2.3 Context (T1 / Peak) & Tool Mix (R/E/B) + '-' fallback for legacy row
        md_23 = md.split("### 2.3 Agentic Trajectory & Navigation")[1].split("### 2.4")[0]
        self.assertIn("Context (T1 / Peak)", md_23)
        self.assertIn("Tool Mix (R/E/B)", md_23)
        self.assertIn("19.0k / 68.0k", md_23)
        self.assertIn("7.0/3.0/3.0", md_23)
        legacy_row_23 = [ln for ln in md_23.splitlines() if "Legacy Codex" in ln][0]
        self.assertIn("| - | - |", legacy_row_23)

        # Tier 4.1 thinking split & Tier 4.3/4.4 formula rows without forbidden literals
        md_41 = md.split("### 4.1 Per-Task Run Matrix")[1].split("### 4.2")[0]
        self.assertIn("(think 2.0k)", md_41)
        md_43 = md.split("### 4.3 Metric Formulas & Field Mapping")[1]
        self.assertIn("thinking_tokens", md_43)
        for forbidden in ("Lowest CPRT", "Cost ROI", "🏆 #1 Speed &amp; Eng", "💎 #1 Pure Accuracy &amp; Quality"):
            self.assertNotIn(forbidden, md_43)

        # HTML parity checks
        tier2_html = html_text.split('id="tier-2"')[1].split('id="tier-3"')[0]
        self.assertIn("(+1 verified on timeout)", tier2_html)
        self.assertIn("(think 2.0k)", tier2_html)
        self.assertIn("⚠ CW unmeasured", tier2_html)
        self.assertIn("Context (T1 / Peak)", tier2_html)
        self.assertIn("Tool Mix (R/E/B)", tier2_html)
        self.assertIn("19.0k / 68.0k", tier2_html)
        self.assertIn("7.0/3.0/3.0", tier2_html)
        tier4_html = html_text.split('id="tier-4"')[1]
        self.assertIn("(think 2.0k)", tier4_html)
        appendix_44 = tier4_html.split("4.4 Metric Formulas &amp; Field Mapping")[1].split("</details>")[0]
        for forbidden in ("Lowest CPRT", "Cost ROI", "🏆 #1 Speed &amp; Eng", "💎 #1 Pure Accuracy &amp; Quality"):
            self.assertNotIn(forbidden, appendix_44)


if __name__ == "__main__":
    unittest.main()
