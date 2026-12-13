"""Behavioral tests for v1.6.0 telemetry normalization, explicit 4-rate pricing, and provenance."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from swe_ai_bench.models import (
    BenchmarkRunRecord,
    CorrectnessMetrics,
    EconomicsMetrics,
    EfficiencyMetrics,
    HygieneMetrics,
    RunMeta,
)
from swe_ai_bench.telemetry import (
    MODEL_CACHE_WRITE_1H_PRICING_PER_1M,
    MODEL_FULL_PRICING_PER_1M,
    MODEL_PRICING_PER_1M,
    _extract_usage_from_mapping,
    estimate_cost_usd,
    parse_agent_telemetry,
    reprice_telemetry_totals,
    resolve_model_cache_write_1h_rate,
    resolve_model_pricing,
)


class TestTelemetryV16(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_benchmark_run_record_v16_fields_and_legacy_compatibility(self) -> None:
        record = BenchmarkRunRecord(
            benchmark_run_id="agy-opus-t1",
            timestamp="2026-12-12T00:00:00Z",
            meta=RunMeta(
                repo_path="/tmp/repo",
                base_commit="abc123",
                task="TASK-001",
                tool="antigravity",
                model="opus-5.5-high",
                isolate_global_config=True,
            ),
            correctness=CorrectnessMetrics(
                pass_at_1=True,
                tests_passed=10,
                tests_failed=0,
                regression_delta=0,
                verification_exit_code=0,
            ),
            efficiency=EfficiencyMetrics(
                total_turns=4,
                patch_application_failures=0,
                files_inspected=5,
                files_edited=2,
                file_relevance_precision=0.4,
                error_self_correction_ratio=1.0,
                tool_calls_read=6,
                tool_calls_edit=2,
                tool_calls_bash=3,
                tool_calls_other=1,
            ),
            economics=EconomicsMetrics(
                prompt_tokens=150000,
                completion_tokens=4000,
                token_in_out_ratio=37.5,
                wall_clock_seconds=45.0,
                timed_out=False,
                estimated_cost_usd=0.55,
                uncached_input_tokens=20000,
                cache_read_tokens=120000,
                cache_creation_tokens=10000,
                thinking_tokens=1500,
                cache_creation_1h_tokens=4000,
                turn1_prompt_tokens=18000,
                peak_prompt_tokens=64000,
                cache_write_unmeasured=True,
                estimated_cache_write_tokens=11500,
            ),
            hygiene=HygieneMetrics(
                lines_added=12,
                lines_deleted=4,
                ground_truth_lines_changed=15,
                diff_churn_score=1.07,
                dependency_hallucination_count=0,
                new_linter_warnings=0,
            ),
        )
        roundtrip = BenchmarkRunRecord.from_dict(json.loads(record.to_json()))
        self.assertTrue(roundtrip.meta.isolate_global_config)
        self.assertEqual(roundtrip.efficiency.tool_calls_read, 6)
        self.assertEqual(roundtrip.efficiency.tool_calls_edit, 2)
        self.assertEqual(roundtrip.efficiency.tool_calls_bash, 3)
        self.assertEqual(roundtrip.efficiency.tool_calls_other, 1)
        self.assertEqual(roundtrip.economics.thinking_tokens, 1500)
        self.assertEqual(roundtrip.economics.cache_creation_1h_tokens, 4000)
        self.assertEqual(roundtrip.economics.turn1_prompt_tokens, 18000)
        self.assertEqual(roundtrip.economics.peak_prompt_tokens, 64000)
        self.assertTrue(roundtrip.economics.cache_write_unmeasured)
        self.assertEqual(roundtrip.economics.estimated_cache_write_tokens, 11500)

        # Pre-v1.6.0 record without any v1.6 additive fields
        legacy_payload = {
            "benchmark_run_id": "legacy-1",
            "timestamp": "2026-12-01T00:00:00Z",
            "meta": {
                "repo_path": "/tmp/repo",
                "base_commit": "abc123",
                "task": "TASK-001",
                "tool": "antigravity",
                "model": "claude-opus-5-5",
            },
            "correctness": {
                "pass_at_1": False,
                "tests_passed": 3,
                "tests_failed": 1,
                "regression_delta": 0,
                "verification_exit_code": 1,
            },
            "efficiency": {
                "total_turns": 2,
                "patch_application_failures": 0,
                "files_inspected": 2,
                "files_edited": 1,
                "file_relevance_precision": 0.5,
                "error_self_correction_ratio": 1.0,
            },
            "economics": {
                "prompt_tokens": 50000,
                "completion_tokens": 1000,
                "token_in_out_ratio": 50.0,
                "wall_clock_seconds": 30.0,
                "timed_out": True,
                "estimated_cost_usd": 0.12,
                "cache_read_tokens": 40000,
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
        legacy = BenchmarkRunRecord.from_dict(legacy_payload)
        self.assertFalse(legacy.meta.isolate_global_config)
        self.assertEqual(legacy.efficiency.tool_calls_read, 0)
        self.assertEqual(legacy.efficiency.tool_calls_bash, 0)
        self.assertEqual(legacy.economics.thinking_tokens, 0)
        self.assertEqual(legacy.economics.cache_creation_1h_tokens, 0)
        self.assertEqual(legacy.economics.turn1_prompt_tokens, 0)
        self.assertEqual(legacy.economics.peak_prompt_tokens, 0)
        self.assertFalse(legacy.economics.cache_write_unmeasured)
        self.assertEqual(legacy.economics.estimated_cache_write_tokens, 0)
        self.assertEqual(legacy.economics.uncached_input_tokens, 10000)
        self.assertEqual(legacy.correctness.failure_reason, "timeout")

    def test_story1_thinking_tokens_3tier_normalization_and_fail_closed(self) -> None:
        # Scenario 1.1: Inclusive agy usage passes arithmetic identity without double-counting
        stdout_11 = json.dumps(
            {
                "usage": {
                    "input_tokens": 154139,
                    "output_tokens": 28181,
                    "thinking_tokens": 17804,
                    "total_tokens": 182320,
                }
            }
        )
        tel_11 = parse_agent_telemetry(
            stdout=stdout_11,
            stderr="",
            edited_files=["a.py"],
            relevant_files=["a.py"],
            model="gemini-4-neon-high",
            tool="antigravity",
        )
        self.assertEqual(tel_11["completion_tokens"], 28181)
        self.assertEqual(tel_11["thinking_tokens"], 17804)
        self.assertEqual(tel_11["prompt_tokens"] + tel_11["completion_tokens"], 182320)

        # Scenario 1.1b: Priority 1 arithmetic identity with disjoint cache tokens
        u_in, u_cr, u_cw, u_c1h, u_out, u_think, has_u = _extract_usage_from_mapping(
            {
                "input_tokens": 10000,
                "cache_read_tokens": 40000,
                "cache_creation_tokens": 5000,
                "output_tokens": 1200,
                "thinking_tokens": 400,
                "total_tokens": 56200,
            },
            tool="custom",
        )
        self.assertTrue(has_u)
        self.assertEqual((u_in, u_cr, u_cw, u_c1h, u_out, u_think), (10000, 40000, 5000, 0, 1200, 400))

        # Scenario 1.2: Inclusive adapter without total_tokens uses guarded tool identity
        tel_12 = parse_agent_telemetry(
            stdout=json.dumps({"usage": {"input_tokens": 10000, "output_tokens": 500, "thinking_tokens": 200}}),
            stderr="",
            edited_files=["a.py"],
            relevant_files=["a.py"],
            model="gemini-4-neon-high",
            tool="antigravity",
        )
        self.assertEqual(tel_12["completion_tokens"], 500)
        self.assertEqual(tel_12["thinking_tokens"], 200)

        # Scenario 1.3: Disjoint thinking tokens are summed for non-inclusive providers
        tel_13 = parse_agent_telemetry(
            stdout=json.dumps(
                {
                    "usage": {
                        "input_tokens": 10000,
                        "output_tokens": 500,
                        "thinking_tokens": 200,
                        "total_tokens": 10700,
                    }
                }
            ),
            stderr="",
            edited_files=["a.py"],
            relevant_files=["a.py"],
            model="gemini-4-neon-high",
            tool="custom",
        )
        self.assertEqual(tel_13["completion_tokens"], 700)
        self.assertEqual(tel_13["thinking_tokens"], 200)

        # Scenario 1.4: Inclusive adapter emitting raw_out < thinking_tokens falls back safely to disjoint
        tel_14 = parse_agent_telemetry(
            stdout=json.dumps({"usage": {"input_tokens": 1000, "output_tokens": 150, "thinking_tokens": 200}}),
            stderr="",
            edited_files=["a.py"],
            relevant_files=["a.py"],
            model="gemini-4-neon-high",
            tool="antigravity",
        )
        self.assertEqual(tel_14["completion_tokens"], 350)
        self.assertEqual(tel_14["thinking_tokens"], 200)

        # Priority 2: OpenAI reasoning sub-keys (output_tokens_details / completion_tokens_details)
        _, _, _, _, c2, t2, has2 = _extract_usage_from_mapping(
            {
                "prompt_tokens": 5000,
                "completion_tokens": 900,
                "completion_tokens_details": {"reasoning_tokens": 350},
            },
            tool="custom",
        )
        self.assertTrue(has2)
        self.assertEqual((c2, t2), (900, 350))

        # Scenario 1.5: Malformed or negative token values fail closed to zero
        res_bad = _extract_usage_from_mapping(
            {"input_tokens": -50, "output_tokens": True, "thinking_tokens": "abc"}
        )
        self.assertEqual(res_bad, (0, 0, 0, 0, 0, 0, False))

    def test_story2_explicit_4rate_pricing_1h_cache_write_and_partial_override(self) -> None:
        self.assertEqual(len(MODEL_FULL_PRICING_PER_1M), 33)
        self.assertEqual(
            {k: (v[0], v[1]) for k, v in MODEL_FULL_PRICING_PER_1M.items()},
            MODEL_PRICING_PER_1M,
        )
        self.assertEqual(MODEL_CACHE_WRITE_1H_PRICING_PER_1M["claude-opus-5-5"], 8.00)
        self.assertEqual(MODEL_CACHE_WRITE_1H_PRICING_PER_1M["claude-sonnet-5-5"], 4.00)
        self.assertEqual(MODEL_CACHE_WRITE_1H_PRICING_PER_1M["claude-haiku-5-5"], 0.20)
        self.assertEqual(MODEL_CACHE_WRITE_1H_PRICING_PER_1M["claude-opus-4-6"], 10.00)
        self.assertEqual(MODEL_CACHE_WRITE_1H_PRICING_PER_1M["claude-sonnet-4-6"], 6.00)
        self.assertEqual(MODEL_CACHE_WRITE_1H_PRICING_PER_1M["gemini-4-neon"], 3.00)
        self.assertEqual(MODEL_CACHE_WRITE_1H_PRICING_PER_1M["gpt-5.3-codex"], 1.75)

        # Scenario 2.1: Explicit 5% cache-read pricing and Codex slugs
        self.assertEqual(
            resolve_model_pricing("claude-opus-5-5"),
            (4.00, 20.00, 0.20, 5.00, "pricing_table"),
        )
        self.assertEqual(
            resolve_model_pricing("gemini-4-neon-high"),
            (3.00, 15.00, 0.15, 3.00, "pricing_table"),
        )
        self.assertEqual(
            resolve_model_pricing("gpt-5.3-codex"),
            (1.75, 14.00, 0.175, 1.75, "pricing_table"),
        )
        self.assertEqual(
            resolve_model_pricing("gpt-5.2-codex"),
            (1.75, 14.00, 0.175, 1.75, "pricing_table"),
        )
        self.assertEqual(
            resolve_model_pricing("gpt-5.2-pro"),
            (21.00, 168.00, 21.00, 21.00, "pricing_table"),
        )

        # Scenario 2.2: Split 5-minute and 1-hour Anthropic cache-write billing
        cost_split = estimate_cost_usd(
            "claude-opus-5-5",
            prompt_tokens=40_000,
            completion_tokens=1_000,
            cache_read_tokens=0,
            cache_creation_tokens=30_000,
            cache_creation_1h_tokens=10_000,
            uncached_input_tokens=10_000,
        )
        self.assertAlmostEqual(cost_split, 0.24, places=6)

        # Clamp 1h tokens when exceeding total cache_creation_tokens or negative
        cost_clamped = estimate_cost_usd(
            "claude-opus-5-5",
            prompt_tokens=10_000,
            completion_tokens=0,
            cache_creation_tokens=10_000,
            cache_creation_1h_tokens=50_000,
            uncached_input_tokens=0,
        )
        self.assertAlmostEqual(cost_clamped, 0.08, places=6)

        # Scenario 2.3: Partial user override expands with fallback multipliers
        r_in, r_out, r_cr, r_cw, r_src = resolve_model_pricing(
            "custom-claude-opus",
            pricing_override={"input": 10.0, "output": 20.0},
        )
        self.assertEqual((r_in, r_out, r_cr, r_cw, r_src), (10.0, 20.0, 1.00, 12.50, "custom_pricing"))
        self.assertEqual(
            resolve_model_cache_write_1h_rate(
                "custom-claude-opus", pricing_override={"input": 10.0, "output": 20.0}
            ),
            20.0,
        )
        self.assertEqual(
            resolve_model_cache_write_1h_rate(
                "custom-claude-opus",
                pricing_override={"input": 10.0, "output": 20.0, "cache_write_1h": 25.0},
            ),
            25.0,
        )

    def test_story3_unmeasured_cache_write_provenance_and_sensitivity_shift(self) -> None:
        # Scenario 3.1: agy Anthropic run with per-turn transcript cache_read deltas summing to 115000
        t_path = self.tmp_dir / "agy_anthropic.jsonl"
        steps = [
            {"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 50000, "cache_read_tokens": 0, "output_tokens": 200},
            {"step_index": 2, "type": "PLANNER_RESPONSE", "input_tokens": 65000, "cache_read_tokens": 50000, "output_tokens": 300},
            {"step_index": 3, "type": "PLANNER_RESPONSE", "input_tokens": 25000, "cache_read_tokens": 115000, "output_tokens": 500},
            # Final read sum matches 2_000_000 across transcript when step 4 hits big cache read drop then no more delta:
            {"step_index": 4, "type": "PLANNER_RESPONSE", "input_tokens": 0, "cache_read_tokens": 1835000, "output_tokens": 0},
        ]
        # Wait: keep deltas exactly summing to 115000 with final totals 140k uncached, 2M cache_read
        # Let's construct 3 steps: cr=[0, 50000, 115000] -> deltas = 50000 + 65000 = 115000!
        # And stdout summary supplies top-level totals (uncached=140000, cache_read=2000000, output=1000)
        steps_clean = [
            {"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 50000, "cache_read_tokens": 0, "output_tokens": 200},
            {"step_index": 2, "type": "PLANNER_RESPONSE", "input_tokens": 50000, "cache_read_tokens": 50000, "output_tokens": 300},
            {"step_index": 3, "type": "PLANNER_RESPONSE", "input_tokens": 40000, "cache_read_tokens": 115000, "output_tokens": 500},
        ]
        t_path.write_text("\n".join(json.dumps(s) for s in steps_clean) + "\n", encoding="utf-8")

        stdout_agy = json.dumps(
            {
                "usage": {
                    "input_tokens": 140000,
                    "cache_read_tokens": 2000000,
                    "output_tokens": 1000,
                }
            }
        )
        tel_primary = parse_agent_telemetry(
            stdout=stdout_agy,
            stderr="",
            edited_files=["a.py"],
            relevant_files=["a.py"],
            model="opus-5.5-high",
            transcript_path=t_path,
            tool="antigravity",
        )
        self.assertTrue(tel_primary["cache_write_unmeasured"])
        self.assertEqual(tel_primary["estimated_cache_write_tokens"], 115000)
        self.assertEqual(tel_primary["turn1_prompt_tokens"], 50000)
        self.assertEqual(tel_primary["peak_prompt_tokens"], 155000)
        # Primary cost: 140k*4/1M (0.56) + 2M*0.20/1M (0.40) + 1k*20/1M (0.02) = 0.98
        self.assertAlmostEqual(tel_primary["estimated_cost_usd"], 0.98, places=6)
        self.assertEqual(tel_primary["cost_source"], "pricing_table")

        # Scenario 3.2: Opt-in sensitivity shift (1h TTL) via reprice_telemetry_totals & parse_agent_telemetry
        shifted = reprice_telemetry_totals(
            model="opus-5.5-high",
            uncached_input_tokens=tel_primary["uncached_input_tokens"],
            cache_read_tokens=tel_primary["cache_read_tokens"],
            cache_creation_tokens=tel_primary["cache_creation_tokens"],
            cache_creation_1h_tokens=tel_primary["cache_creation_1h_tokens"],
            completion_tokens=tel_primary["completion_tokens"],
            telemetry_source=tel_primary["telemetry_source"],
            estimated_cache_write_tokens=tel_primary["estimated_cache_write_tokens"],
            cache_write_unmeasured=tel_primary["cache_write_unmeasured"],
            estimate_unmeasured_cache_writes=True,
            cache_write_ttl="1h",
        )
        self.assertFalse(shifted["cache_write_unmeasured"])
        self.assertEqual(shifted["estimated_cache_write_tokens"], 115000)
        self.assertEqual(shifted["uncached_input_tokens"], 25000)
        self.assertEqual(shifted["cache_creation_tokens"], 115000)
        self.assertEqual(shifted["cache_creation_1h_tokens"], 115000)
        self.assertEqual(
            shifted["uncached_input_tokens"] + shifted["cache_read_tokens"] + shifted["cache_creation_tokens"],
            tel_primary["prompt_tokens"],
        )
        # Incremental surcharge: (8.00 - 4.00) * 115000 / 1M = 0.46 -> 0.98 + 0.46 = 1.44
        self.assertAlmostEqual(shifted["estimated_cost_usd"], 1.44, places=6)
        self.assertEqual(shifted["cost_source"], "pricing_table+cache_write_est")

        # Scenario 3.3: Provider cost with explicit cache writes OR Gemini model -> not unmeasured, bound=0
        tel_claude = parse_agent_telemetry(
            stdout=json.dumps(
                {
                    "type": "result",
                    "total_cost_usd": 0.095,
                    "usage": {
                        "input_tokens": 5000,
                        "cache_creation_input_tokens": 15000,
                        "cache_read_input_tokens": 80000,
                        "output_tokens": 600,
                    },
                }
            ),
            stderr="",
            edited_files=["a.py"],
            relevant_files=["a.py"],
            model="claude-opus-5-5",
            tool="claude-code",
        )
        self.assertFalse(tel_claude["cache_write_unmeasured"])
        self.assertEqual(tel_claude["estimated_cache_write_tokens"], 0)

        tel_gemini = parse_agent_telemetry(
            stdout=json.dumps({"usage": {"input_tokens": 50000, "cache_read_tokens": 100000, "output_tokens": 500}}),
            stderr="",
            edited_files=["a.py"],
            relevant_files=["a.py"],
            model="gemini-4-neon-high",
            transcript_path=t_path,
            tool="antigravity",
        )
        self.assertFalse(tel_gemini["cache_write_unmeasured"])
        self.assertEqual(tel_gemini["estimated_cache_write_tokens"], 0)

    def test_story4_claude_stream_json_dedup_model_usage_timeout_and_safety(self) -> None:
        # Scenario 4.1: stream-json deduplicates message.id and avoids double-counting against result
        stream_lines = [
            json.dumps({"type": "system", "session_id": "sess-stream-001"}),
            json.dumps(
                {
                    "type": "assistant",
                    "session_id": "sess-stream-001",
                    "message": {
                        "id": "msg_01",
                        "model": "claude-opus-5-5",
                        "usage": {"input_tokens": 100, "cache_creation_input_tokens": 5000, "cache_read_input_tokens": 0, "output_tokens": 10},
                        "content": [{"type": "tool_use", "id": "tu_1", "name": "Read", "input": {"file_path": "/wt/src/auth.py"}}],
                    },
                }
            ),
            json.dumps(
                {
                    "type": "assistant",
                    "session_id": "sess-stream-001",
                    "message": {
                        "id": "msg_01",
                        "model": "claude-opus-5-5",
                        "usage": {"input_tokens": 100, "cache_creation_input_tokens": 5000, "cache_read_input_tokens": 0, "output_tokens": 120},
                        "content": [{"type": "tool_use", "id": "tu_1", "name": "Read", "input": {"file_path": "/wt/src/auth.py"}}],
                    },
                }
            ),
            json.dumps(
                {
                    "type": "assistant",
                    "session_id": "sess-stream-001",
                    "message": {
                        "id": "msg_02",
                        "model": "claude-opus-5-5",
                        "usage": {"input_tokens": 200, "cache_creation_input_tokens": 10000, "cache_read_input_tokens": 5000, "output_tokens": 300},
                        "content": [
                            {"type": "tool_use", "id": "tu_2", "name": "Bash", "input": {"command": "pytest tests/test_auth.py"}},
                            {"type": "tool_use", "id": "tu_3", "name": "Edit", "input": {"file_path": "/wt/src/auth.py"}},
                        ],
                    },
                }
            ),
            json.dumps(
                {
                    "type": "result",
                    "subtype": "success",
                    "num_turns": 3,
                    "total_cost_usd": 0.095,
                    "session_id": "sess-stream-001",
                    "usage": {
                        "input_tokens": 5000,
                        "cache_creation_input_tokens": 15000,
                        "cache_read_input_tokens": 80000,
                        "output_tokens": 600,
                        "cache_creation": {"ephemeral_5m_input_tokens": 10000, "ephemeral_1h_input_tokens": 5000},
                    },
                    "modelUsage": {
                        "claude-opus-5-5": {
                            "inputTokens": 4000,
                            "outputTokens": 500,
                            "cacheReadInputTokens": 80000,
                            "cacheCreationInputTokens": 15000,
                            "costUSD": 0.094,
                        },
                        "claude-haiku-5-5": {
                            "inputTokens": 1000,
                            "outputTokens": 100,
                            "cacheReadInputTokens": 0,
                            "cacheCreationInputTokens": 0,
                            "costUSD": 0.001,
                        },
                    },
                }
            ),
        ]
        tel_41 = parse_agent_telemetry(
            stdout="\n".join(stream_lines) + "\n",
            stderr="",
            edited_files=["src/auth.py"],
            relevant_files=["src/auth.py"],
            model="claude-opus-5-5",
            worktree_path="/wt",
            tool="claude-code",
        )
        self.assertEqual(tel_41["uncached_input_tokens"], 5000)
        self.assertEqual(tel_41["cache_read_tokens"], 80000)
        self.assertEqual(tel_41["cache_creation_tokens"], 15000)
        self.assertEqual(tel_41["cache_creation_1h_tokens"], 5000)
        self.assertEqual(tel_41["prompt_tokens"], 100000)
        self.assertEqual(tel_41["completion_tokens"], 600)
        self.assertEqual(tel_41["total_turns"], 3)
        self.assertEqual(tel_41["tool_calls_read"], 1)
        self.assertEqual(tel_41["tool_calls_bash"], 1)
        self.assertEqual(tel_41["tool_calls_edit"], 1)
        self.assertEqual(tel_41["files_inspected"], 1)
        self.assertEqual(tel_41["turn1_prompt_tokens"], 5100)
        self.assertEqual(tel_41["peak_prompt_tokens"], 15200)
        self.assertEqual(tel_41["cost_source"], "provider")
        self.assertAlmostEqual(tel_41["estimated_cost_usd"], 0.095, places=6)

        # Custom pricing overrides provider total_cost_usd and prices multi-model entries individually
        tel_41_custom = parse_agent_telemetry(
            stdout="\n".join(stream_lines) + "\n",
            stderr="",
            edited_files=["src/auth.py"],
            relevant_files=["src/auth.py"],
            model="claude-opus-5-5",
            worktree_path="/wt",
            tool="claude-code",
            custom_pricing_catalog={
                "claude-opus-5-5": {"input": 10.0, "output": 20.0, "cache_read": 1.0, "cache_write": 12.5, "cache_write_1h": 20.0},
                "claude-haiku-5-5": {"input": 1.0, "output": 2.0, "cache_read": 0.1, "cache_write": 1.25},
            },
        )
        self.assertEqual(tel_41_custom["cost_source"], "custom_pricing")
        # opus: 4k*10/1M (0.04) + 80k*1/1M (0.08) + 10k*12.5/1M (0.125) + 5k*20/1M (0.10) + 500*20/1M (0.01) = 0.355
        # haiku: 1k*1/1M (0.001) + 100*2/1M (0.0002) = 0.0012 -> total 0.3562
        self.assertAlmostEqual(tel_41_custom["estimated_cost_usd"], 0.3562, places=6)

        # Scenario 4.2a & 4.3: Timeout before final result + truncated last JSON line
        timeout_stream = "\n".join(
            [
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "id": "m1",
                            "usage": {"input_tokens": 1000, "cache_creation_input_tokens": 2000, "cache_read_input_tokens": 0, "output_tokens": 50},
                            "content": [{"type": "tool_use", "name": "Read", "input": {"file_path": "/wt/src/a.py"}}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "id": "m1",
                            "usage": {"input_tokens": 1000, "cache_creation_input_tokens": 2000, "cache_read_input_tokens": 0, "output_tokens": 150},
                            "content": [{"type": "tool_use", "name": "Read", "input": {"file_path": "/wt/src/a.py"}}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "id": "m2",
                            "usage": {"input_tokens": 500, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 3000, "output_tokens": 200},
                            "content": [{"type": "tool_use", "name": "Grep", "input": {"path": "/wt/src/b.py", "pattern": "def\\s+login"}}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "id": "m3",
                            "usage": {"input_tokens": 300, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 4500, "output_tokens": 100},
                            "content": [{"type": "tool_use", "name": "Bash", "input": {"command": "pytest"}}],
                        },
                    }
                ),
                '{"type": "assistant", "truncated": ',
            ]
        )
        tel_42_stream = parse_agent_telemetry(
            stdout=timeout_stream,
            stderr="",
            edited_files=["src/a.py"],
            relevant_files=["src/a.py", "src/b.py"],
            model="claude-opus-5-5",
            worktree_path="/wt",
            tool="claude-code",
        )
        self.assertEqual(tel_42_stream["telemetry_source"], "native")
        self.assertEqual(tel_42_stream["total_turns"], 3)
        self.assertEqual(tel_42_stream["uncached_input_tokens"], 1800)
        self.assertEqual(tel_42_stream["cache_creation_tokens"], 3000)
        self.assertEqual(tel_42_stream["cache_read_tokens"], 7500)
        self.assertEqual(tel_42_stream["completion_tokens"], 450)
        self.assertEqual(tel_42_stream["tool_calls_read"], 2)
        self.assertEqual(tel_42_stream["tool_calls_bash"], 1)
        self.assertEqual(tel_42_stream["files_inspected"], 2)  # src/a.py and src/b.py (not regex pattern)

        # Scenario 4.2b & 4.3: Claude session JSONL lookup via CLAUDE_CONFIG_DIR + unsafe session_id guard
        claude_cfg = self.tmp_dir / "claude_cfg"
        proj_dir = claude_cfg / "projects" / "-tmp-wt"
        proj_dir.mkdir(parents=True)
        sess_file = proj_dir / "sess-timeout-99.jsonl"
        sess_file.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "assistant",
                            "message": {
                                "id": "s1",
                                "usage": {"input_tokens": 2000, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 4000, "output_tokens": 100},
                                "content": [{"type": "tool_use", "name": "Glob", "input": {"pattern": "src/globbed.py"}}],
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "type": "assistant",
                            "message": {
                                "id": "s2",
                                "usage": {"input_tokens": 400, "cache_read_input_tokens": 6000, "cache_creation_input_tokens": 0, "output_tokens": 250},
                                "content": [{"type": "tool_use", "name": "Write", "input": {"file_path": "/wt/src/out.py"}}],
                            },
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        # Unsafe traversal session_id must NOT find decoy outside projects
        (self.tmp_dir / "outside.jsonl").write_text(
            json.dumps({"type": "assistant", "message": {"id": "bad", "usage": {"input_tokens": 99999, "output_tokens": 999}}}) + "\n",
            encoding="utf-8",
        )
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_cfg)}, clear=False):
            tel_unsafe = parse_agent_telemetry(
                stdout=json.dumps({"type": "system", "session_id": "../../outside"}),
                stderr="",
                edited_files=["src/a.py"],
                relevant_files=["src/a.py"],
                model="claude-opus-5-5",
                tool="claude-code",
            )
            self.assertEqual(tel_unsafe["telemetry_source"], "estimated")

            # Valid session_id recovers transcript when stdout lacks usage
            tel_sess = parse_agent_telemetry(
                stdout=json.dumps({"type": "system", "session_id": "sess-timeout-99"}),
                stderr="",
                edited_files=["src/out.py"],
                relevant_files=["src/out.py"],
                model="claude-opus-5-5",
                worktree_path="/wt",
                tool="claude-code",
            )
            self.assertEqual(tel_sess["telemetry_source"], "transcript")
            self.assertEqual(tel_sess["uncached_input_tokens"], 2400)
            self.assertEqual(tel_sess["cache_read_tokens"], 6000)
            self.assertEqual(tel_sess["cache_creation_tokens"], 4000)
            self.assertEqual(tel_sess["completion_tokens"], 350)
            self.assertEqual(tel_sess["total_turns"], 2)
            self.assertEqual(tel_sess["files_inspected"], 2)

            # allow_host_transcript_lookup=False prevents reading host CLAUDE_CONFIG_DIR
            tel_rescore = parse_agent_telemetry(
                stdout=json.dumps({"type": "system", "session_id": "sess-timeout-99"}),
                stderr="",
                edited_files=["src/out.py"],
                relevant_files=["src/out.py"],
                model="claude-opus-5-5",
                worktree_path="/wt",
                tool="claude-code",
                allow_host_transcript_lookup=False,
            )
            self.assertEqual(tel_rescore["telemetry_source"], "estimated")

    def test_story4_claude_split_tool_frames_turns_and_unreliable_non_anthropic_cost(self) -> None:
        # Gemini via LiteLLM streams parallel tool_use calls across separate assistant frames sharing message.id,
        # and Claude Code reports costBasis="unknown" priced at Opus $4/$20 rates instead of Gemini $3/$15/$0.15.
        gemini_litellm_stream = "\n".join(
            [
                json.dumps({"type": "system", "session_id": "sess-gem-1"}),
                # API Turn 1: 3 parallel calls split across 3 assistant frames sharing msg_g1
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "id": "msg_g1",
                            "content": [{"type": "tool_use", "id": "call_1", "name": "Read", "input": {"file_path": "/wt/a.go"}}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "id": "msg_g1",
                            "content": [{"type": "tool_use", "id": "call_2", "name": "Read", "input": {"file_path": "/wt/b.go"}}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "id": "msg_g1",
                            "content": [{"type": "tool_use", "id": "call_3", "name": "Bash", "input": {"command": "go test ./..."}}],
                        },
                    }
                ),
                # API Turn 2: 2 parallel calls sharing msg_g2
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "id": "msg_g2",
                            "content": [{"type": "tool_use", "id": "call_4", "name": "Edit", "input": {"file_path": "/wt/a.go"}}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "id": "msg_g2",
                            "content": [{"type": "tool_use", "id": "call_5", "name": "Edit", "input": {"file_path": "/wt/b.go"}}],
                        },
                    }
                ),
                # API Turn 3: final summary text msg_g3
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "id": "msg_g3",
                            "content": [{"type": "text", "text": "Done"}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "result",
                        "subtype": "success",
                        "num_turns": 6,
                        "total_cost_usd": 0.9012,
                        "session_id": "sess-gem-1",
                        "usage": {
                            "input_tokens": 100000,
                            "cache_creation_input_tokens": 0,
                            "cache_read_input_tokens": 400000,
                            "output_tokens": 10000,
                        },
                        "modelUsage": {
                            "gemini-4-neon-high": {
                                "inputTokens": 100000,
                                "outputTokens": 10000,
                                "cacheReadInputTokens": 400000,
                                "cacheCreationInputTokens": 0,
                                "costUSD": 0.9012,
                                "costBasis": "unknown",
                            }
                        },
                    }
                ),
            ]
        )
        tel_gem = parse_agent_telemetry(
            stdout=gemini_litellm_stream,
            stderr="",
            edited_files=["a.go", "b.go"],
            relevant_files=["a.go", "b.go"],
            model="gemini-4-neon-high",
            worktree_path="/wt",
            tool="claude-code",
        )
        # True deduplicated API turns = 3 (msg_g1, msg_g2, msg_g3), not 6 tool-call frames
        self.assertEqual(tel_gem["total_turns"], 3)
        self.assertEqual(tel_gem["tool_calls_read"], 2)
        self.assertEqual(tel_gem["tool_calls_bash"], 1)
        self.assertEqual(tel_gem["tool_calls_edit"], 2)
        # Re-priced at Gemini 4 Neon ($3/1M in, $15/1M out, $0.15/1M cache read) instead of Opus-rate 0.9012
        # 100k*3/1M ($0.30) + 400k*0.15/1M ($0.06) + 10k*15/1M ($0.15) = $0.51
        self.assertEqual(tel_gem["cost_source"], "pricing_table")
        self.assertAlmostEqual(tel_gem["estimated_cost_usd"], 0.51, places=6)

        # Anthropic model with costBasis="list" continues to trust provider cost
        opus_list_stream = "\n".join(
            [
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "id": "msg_o1",
                            "content": [{"type": "tool_use", "id": "tu_1", "name": "Bash", "input": {"command": "go test ./..."}}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "result",
                        "subtype": "success",
                        "num_turns": 1,
                        "total_cost_usd": 0.3433,
                        "usage": {"input_tokens": 1000, "cache_creation_input_tokens": 10000, "cache_read_input_tokens": 100000, "output_tokens": 500},
                        "modelUsage": {
                            "claude-opus-5-5-high": {
                                "inputTokens": 1000,
                                "outputTokens": 500,
                                "cacheReadInputTokens": 100000,
                                "cacheCreationInputTokens": 10000,
                                "costUSD": 0.3433,
                                "costBasis": "list",
                            }
                        },
                    }
                ),
            ]
        )
        tel_opus = parse_agent_telemetry(
            stdout=opus_list_stream,
            stderr="",
            edited_files=["a.go"],
            relevant_files=["a.go"],
            model="claude-opus-5-5-high",
            worktree_path="/wt",
            tool="claude-code",
        )
        self.assertEqual(tel_opus["cost_source"], "provider")
        self.assertAlmostEqual(tel_opus["estimated_cost_usd"], 0.3433, places=6)
        self.assertEqual(tel_opus["total_turns"], 1)

    def test_story5_codex_subset_cache_cumulative_guard_rollout_and_paths(self) -> None:
        # Scenario 5.1: Simultaneous subset cached_input_tokens + disjoint cache_write_input_tokens
        codex_51 = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "0194-s1"}),
                json.dumps(
                    {
                        "type": "turn.completed",
                        "usage": {
                            "input_tokens": 100000,
                            "cached_input_tokens": 80000,
                            "cache_write_input_tokens": 5000,
                            "output_tokens": 1200,
                            "reasoning_output_tokens": 400,
                        },
                    }
                ),
            ]
        )
        tel_51 = parse_agent_telemetry(
            stdout=codex_51,
            stderr="",
            edited_files=["a.py"],
            relevant_files=["a.py"],
            model="gpt-5.3-codex",
            tool="codex",
        )
        self.assertEqual(tel_51["cache_read_tokens"], 80000)
        self.assertEqual(tel_51["cache_creation_tokens"], 5000)
        self.assertEqual(tel_51["uncached_input_tokens"], 15000)
        self.assertEqual(tel_51["prompt_tokens"], 100000)
        self.assertEqual(tel_51["completion_tokens"], 1200)
        self.assertEqual(tel_51["thinking_tokens"], 400)

        # Scenario 5.2: Cumulative multi-turn turn.completed guard collapses monotonic snapshots
        codex_52_cum = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "0194-cum"}),
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 40000, "cached_input_tokens": 20000, "output_tokens": 300}}),
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 95000, "cached_input_tokens": 70000, "output_tokens": 800}}),
            ]
        )
        tel_52_cum = parse_agent_telemetry(
            stdout=codex_52_cum,
            stderr="",
            edited_files=["a.py"],
            relevant_files=["a.py"],
            model="gpt-5.3-codex",
            tool="codex",
        )
        self.assertEqual(tel_52_cum["prompt_tokens"], 95000)
        self.assertEqual(tel_52_cum["cache_read_tokens"], 70000)
        self.assertEqual(tel_52_cum["uncached_input_tokens"], 25000)
        self.assertEqual(tel_52_cum["completion_tokens"], 800)

        # Non-monotonic incremental turn.completed events sum normally
        codex_52_inc = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "0194-inc"}),
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 40000, "cached_input_tokens": 20000, "output_tokens": 300}}),
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 30000, "cached_input_tokens": 25000, "output_tokens": 400}}),
            ]
        )
        tel_52_inc = parse_agent_telemetry(
            stdout=codex_52_inc,
            stderr="",
            edited_files=["a.py"],
            relevant_files=["a.py"],
            model="gpt-5.3-codex",
            tool="codex",
        )
        self.assertEqual(tel_52_inc["prompt_tokens"], 70000)
        self.assertEqual(tel_52_inc["cache_read_tokens"], 45000)
        self.assertEqual(tel_52_inc["uncached_input_tokens"], 25000)
        self.assertEqual(tel_52_inc["completion_tokens"], 700)

        # Scenario 5.3: Timeout rollout log fallback, item.* turn counting, nested path extraction & tool mix
        codex_home = self.tmp_dir / "codex_home"
        rollout_dir = codex_home / "sessions" / "2026" / "12" / "12"
        rollout_dir.mkdir(parents=True)
        rollout_path = rollout_dir / "rollout-2026-12-12T00-00-00-0194-abc.jsonl"
        rollout_rows = [
            json.dumps({"type": "session_meta", "payload": {"id": "0194-abc", "cwd": "/wt"}}),
            json.dumps(
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 12000,
                                "cached_input_tokens": 0,
                                "output_tokens": 200,
                                "reasoning_output_tokens": 50,
                            },
                            "last_token_usage": {
                                "input_tokens": 12000,
                                "cached_input_tokens": 0,
                                "output_tokens": 200,
                                "reasoning_output_tokens": 50,
                            },
                        },
                    },
                }
            ),
            # Duplicate heartbeat emission of exact same total_token_usage must not double-count turns
            json.dumps(
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 12000,
                                "cached_input_tokens": 0,
                                "output_tokens": 200,
                                "reasoning_output_tokens": 50,
                            },
                            "last_token_usage": {
                                "input_tokens": 12000,
                                "cached_input_tokens": 0,
                                "output_tokens": 200,
                                "reasoning_output_tokens": 50,
                            },
                        },
                    },
                }
            ),
            json.dumps(
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 45000,
                                "cached_input_tokens": 25000,
                                "output_tokens": 700,
                                "reasoning_output_tokens": 200,
                            },
                            "last_token_usage": {
                                "input_tokens": 33000,
                                "cached_input_tokens": 25000,
                                "output_tokens": 500,
                                "reasoning_output_tokens": 150,
                            },
                        },
                    },
                }
            ),
        ]
        rollout_path.write_text("\n".join(rollout_rows) + "\n", encoding="utf-8")

        codex_timeout_stdout = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "0194-abc"}),
                json.dumps({"type": "item.completed", "item": {"id": "i1", "type": "command_execution", "command": "cat src/app.py tests/test_app.py ../../etc/passwd"}}),
                json.dumps({"type": "item.completed", "item": {"id": "i2", "type": "mcp_tool_call", "arguments": {"path": "/wt/src/helper.py"}}}),
                json.dumps({"type": "item.completed", "item": {"id": "i3", "type": "file_change", "changes": [{"path": "src/app.py", "kind": "update"}]}}),
                json.dumps({"type": "item.completed", "item": {"id": "i4", "type": "agent_message", "text": "partial"}}),
            ]
        )
        with patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}, clear=False):
            tel_53 = parse_agent_telemetry(
                stdout=codex_timeout_stdout,
                stderr="",
                edited_files=["src/app.py"],
                relevant_files=["src/app.py", "tests/test_app.py"],
                model="gpt-5.3-codex",
                worktree_path="/wt",
                tool="codex",
            )
            # allow_host_transcript_lookup=False blocks host CODEX_HOME rollout lookup
            tel_53_no_host = parse_agent_telemetry(
                stdout=codex_timeout_stdout,
                stderr="",
                edited_files=["src/app.py"],
                relevant_files=["src/app.py", "tests/test_app.py"],
                model="gpt-5.3-codex",
                worktree_path="/wt",
                tool="codex",
                allow_host_transcript_lookup=False,
            )
        self.assertEqual(tel_53["telemetry_source"], "transcript")
        self.assertEqual(tel_53["prompt_tokens"], 45000)
        self.assertEqual(tel_53["cache_read_tokens"], 25000)
        self.assertEqual(tel_53["uncached_input_tokens"], 20000)
        self.assertEqual(tel_53["completion_tokens"], 700)
        self.assertEqual(tel_53["thinking_tokens"], 200)
        self.assertEqual(tel_53["turn1_prompt_tokens"], 12000)
        self.assertEqual(tel_53["peak_prompt_tokens"], 33000)
        self.assertEqual(tel_53["total_turns"], 4)
        self.assertEqual(tel_53["files_inspected"], 3)  # src/app.py, tests/test_app.py, src/helper.py (no ../../etc/passwd)
        self.assertEqual(tel_53["tool_calls_bash"], 1)
        self.assertEqual(tel_53["tool_calls_edit"], 1)
        self.assertEqual(tel_53["tool_calls_other"], 1)
        self.assertEqual(tel_53["tool_calls_read"], 0)
        self.assertEqual(tel_53_no_host["telemetry_source"], "estimated")

    def test_hook_denials_preserved_for_codex_rollout_and_claude_session_logs(self) -> None:
        # 1. Codex rollout JSONL parsed -> stderr hook denial must still be counted
        cx_rollout = self.tmp_dir / "rollout-hook.jsonl"
        cx_rollout.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "event_msg",
                            "payload": {
                                "type": "token_count",
                                "info": {
                                    "total_token_usage": {
                                        "input_tokens": 2000,
                                        "cached_input_tokens": 500,
                                        "output_tokens": 100,
                                    }
                                },
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "type": "response_item",
                            "payload": {
                                "type": "function_call_output",
                                "output": "tool call denied by pre-tool hook: SDLC Policy Violation",
                            },
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        tel_cx_both = parse_agent_telemetry(
            stdout=json.dumps({"type": "thread.started", "thread_id": "t-hook"}),
            stderr="blocked by pre-tool hook: cannot write src/app.py\n",
            edited_files=[],
            relevant_files=["src/app.py"],
            model="gpt-5.3-codex",
            transcript_path=cx_rollout,
            tool="codex",
        )
        # Rollout function_call_output denial is counted cleanly
        self.assertEqual(tel_cx_both["hook_denials"], 1)

        # Codex rollout with session_meta + turn_context + token_count + stderr denial must still detect stderr denial
        cx_rollout_only_tc = self.tmp_dir / "rollout-tc-only.jsonl"
        cx_rollout_only_tc.write_text(
            "\n".join(
                [
                    json.dumps({"type": "session_meta", "payload": {"id": "0194-abc", "cwd": "/wt"}}),
                    json.dumps({"type": "turn_context", "payload": {}}),
                    json.dumps(
                        {
                            "type": "event_msg",
                            "payload": {
                                "type": "token_count",
                                "info": {"total_token_usage": {"input_tokens": 1000, "output_tokens": 50}},
                            },
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        tel_cx_stderr = parse_agent_telemetry(
            stdout="",
            stderr="tool call denied by pre-tool hook: SDLC Policy Violation\n",
            edited_files=[],
            relevant_files=["src/app.py"],
            model="gpt-5.3-codex",
            transcript_path=cx_rollout_only_tc,
            tool="codex",
        )
        self.assertEqual(tel_cx_stderr["hook_denials"], 1)

        # 2. Claude session JSONL: user tool_result is_error denial is counted; zero-denial session falls back to stderr
        cl_sess_denial = self.tmp_dir / "claude-hook-session.jsonl"
        cl_sess_denial.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "assistant",
                            "message": {
                                "id": "msg_h1",
                                "usage": {"input_tokens": 500, "output_tokens": 40},
                                "content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": "src/app.py"}}],
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "type": "user",
                            "message": {
                                "content": [
                                    {
                                        "type": "tool_result",
                                        "is_error": True,
                                        "content": "tool call denied by pre-tool hook: blocked edit",
                                    }
                                ]
                            },
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        tel_cl_sess = parse_agent_telemetry(
            stdout="",
            stderr="",
            edited_files=[],
            relevant_files=["src/app.py"],
            model="claude-opus-5-5",
            transcript_path=cl_sess_denial,
            tool="claude",
        )
        self.assertEqual(tel_cl_sess["hook_denials"], 1)

        cl_sess_clean = self.tmp_dir / "claude-clean-session.jsonl"
        cl_sess_clean.write_text(
            "\n".join(
                [
                    json.dumps({"type": "system", "subtype": "init"}),
                    json.dumps({"type": "progress", "data": {}}),
                    json.dumps(
                        {
                            "type": "assistant",
                            "message": {
                                "id": "msg_h2",
                                "usage": {"input_tokens": 500, "output_tokens": 40},
                                "content": [],
                            },
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        tel_cl_stderr = parse_agent_telemetry(
            stdout="",
            stderr="PreToolUse denied: SDLC Policy Violation\n",
            edited_files=[],
            relevant_files=["src/app.py"],
            model="claude-opus-5-5",
            transcript_path=cl_sess_clean,
            tool="claude",
        )
        self.assertEqual(tel_cl_stderr["hook_denials"], 1)


if __name__ == "__main__":
    unittest.main()
