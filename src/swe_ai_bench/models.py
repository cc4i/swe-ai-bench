"""Data models and 4-layer telemetry schemas for swe-ai-bench."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class MatrixEntry:
    """Single (tool, model) execution entry in the benchmark matrix."""

    tool: str
    model: str
    command_template: str | None = None
    env: dict[str, str] = field(default_factory=dict)


@dataclass
class TaskSpec:
    """Definition of a single reproducible benchmark task."""

    task_id: str
    base_commit: str
    prompt: str
    test_patch_path: Path | None = None
    ground_truth_patch_path: Path | None = None
    relevant_files: list[str] = field(default_factory=list)
    ground_truth_lines_changed: int = 0
    test_cmd: list[str] | None = None


@dataclass
class RunMeta:
    repo_path: str
    base_commit: str
    task: str
    tool: str
    model: str


@dataclass
class CorrectnessMetrics:
    pass_at_1: bool
    tests_passed: int
    tests_failed: int
    regression_delta: int
    verification_exit_code: int


@dataclass
class EfficiencyMetrics:
    total_turns: int
    patch_application_failures: int
    files_inspected: int
    files_edited: int
    file_relevance_precision: float
    error_self_correction_ratio: float


@dataclass
class EconomicsMetrics:
    prompt_tokens: int
    completion_tokens: int
    token_in_out_ratio: float
    wall_clock_seconds: float
    timed_out: bool
    estimated_cost_usd: float


@dataclass
class HygieneMetrics:
    lines_added: int
    lines_deleted: int
    ground_truth_lines_changed: int
    diff_churn_score: float
    dependency_hallucination_count: int
    new_linter_warnings: int


@dataclass
class BenchmarkRunRecord:
    """Complete 4-layer telemetry record for a single (task, tool, model) run."""

    benchmark_run_id: str
    timestamp: str
    meta: RunMeta
    correctness: CorrectnessMetrics
    efficiency: EfficiencyMetrics
    economics: EconomicsMetrics
    hygiene: HygieneMetrics

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=False)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BenchmarkRunRecord:
        return cls(
            benchmark_run_id=str(data["benchmark_run_id"]),
            timestamp=str(data.get("timestamp", "")),
            meta=RunMeta(**data["meta"]),
            correctness=CorrectnessMetrics(**data["correctness"]),
            efficiency=EfficiencyMetrics(**data["efficiency"]),
            economics=EconomicsMetrics(**data["economics"]),
            hygiene=HygieneMetrics(**data["hygiene"]),
        )
