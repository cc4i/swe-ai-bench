"""Data models and 4-layer telemetry schemas for swe-ai-bench."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
import json
from pathlib import Path
import re
from typing import Any

_EFFORT_SUFFIXES = ("-xhigh", "-high", "-medium", "-low", "-max", "-none")
_CLAUDE_ALIAS_RE = re.compile(r"^(?:claude-)?(opus|sonnet|haiku)-(\d+)[.-](\d+)$")
_HARNESS_ALIAS_MAP: dict[str, str] = {
    "antigravity": "agy",
    "agy": "agy",
    "claude-code": "claude",
    "claude": "claude",
    "codex": "codex",
    "codex-cli": "codex",
}


def normalize_canonical_harness(tool: str) -> str:
    """Normalize tool names/aliases into canonical harness keys ('agy', 'claude', 'codex', or 'custom')."""
    return _HARNESS_ALIAS_MAP.get(tool.strip().lower(), "custom")


def normalize_canonical_model(model: str) -> str:
    """Normalize tool-specific model aliases and effort suffixes into a canonical model key."""
    norm = model.strip().lower()
    for suffix in _EFFORT_SUFFIXES:
        if norm.endswith(suffix) and len(norm) > len(suffix):
            norm = norm[: -len(suffix)]
            break
    m = _CLAUDE_ALIAS_RE.match(norm)
    if m:
        family, major, minor = m.group(1), m.group(2), m.group(3)
        return f"claude-{family}-{major}-{minor}"
    return norm


@dataclass(frozen=True)
class MatrixEntry:
    """Single execution configuration entry in the benchmark matrix."""

    tool: str
    model: str
    command_template: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    id: str | None = None
    label: str | None = None
    canonical_model: str | None = None
    argv: tuple[str, ...] | None = None
    timeout_seconds: int | None = None
    pricing: dict[str, float] | None = None
    image: str | None = None
    machine_type: str | None = None
    cloud_secret: str | None = None

    @property
    def config_id(self) -> str:
        return self.id if self.id else f"{self.tool}:{self.model}"

    @property
    def display_label(self) -> str:
        if self.label:
            return self.label
        if self.id:
            return self.id
        return f"{self.tool} / {self.model}"

    @property
    def effective_canonical_model(self) -> str:
        if self.canonical_model:
            return self.canonical_model
        return normalize_canonical_model(self.model)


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
    prompt_quality: str = "unknown"
    prompt_gaps: list[str] = field(default_factory=list)
    difficulty: str = "Medium"
    effort_score: int = 0
    recommended_timeout_seconds: int | None = None
    task_origin: str = "commit"
    parent_commit: str | None = None
    slicer_model: str | None = None


@dataclass
class RunMeta:
    repo_path: str
    base_commit: str
    task: str
    tool: str
    model: str
    config_id: str = ""
    label: str = ""
    canonical_model: str = ""
    trial_index: int = 1
    content_hash: str = ""
    artifact_dir: str = ""
    isolate_global_config: bool = False
    execution_backend: str = "local"
    cloud_build_id: str | None = None
    cloud_machine_type: str | None = None
    harness_image: str | None = None
    harness_version: str | None = None

    def __post_init__(self) -> None:
        if not self.config_id:
            self.config_id = f"{self.tool}:{self.model}"
        if not self.label:
            self.label = f"{self.tool} / {self.model}"
        if not self.canonical_model:
            self.canonical_model = normalize_canonical_model(self.model)


@dataclass
class CorrectnessMetrics:
    pass_at_1: bool
    tests_passed: int
    tests_failed: int
    regression_delta: int
    verification_exit_code: int
    failure_reason: str = "passed"
    fail_to_pass_passed: int = 0
    fail_to_pass_total: int = 0
    pass_to_pass_passed: int = 0
    pass_to_pass_total: int = 0
    test_framework: str = "generic"


@dataclass
class EfficiencyMetrics:
    total_turns: int
    patch_application_failures: int
    files_inspected: int
    files_edited: int
    file_relevance_precision: float
    error_self_correction_ratio: float
    hook_denials: int = 0
    tool_calls_read: int = 0
    tool_calls_edit: int = 0
    tool_calls_bash: int = 0
    tool_calls_other: int = 0


@dataclass
class EconomicsMetrics:
    prompt_tokens: int
    completion_tokens: int
    token_in_out_ratio: float
    wall_clock_seconds: float
    timed_out: bool
    estimated_cost_usd: float
    uncached_input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    cache_hit_rate: float = 0.0
    telemetry_source: str = "unknown"
    cost_source: str = "estimated"
    thinking_tokens: int = 0
    cache_creation_1h_tokens: int = 0
    turn1_prompt_tokens: int = 0
    peak_prompt_tokens: int = 0
    cache_write_unmeasured: bool = False
    estimated_cache_write_tokens: int = 0


@dataclass
class HygieneMetrics:
    lines_added: int
    lines_deleted: int
    ground_truth_lines_changed: int
    diff_churn_score: float
    dependency_hallucination_count: int
    new_linter_warnings: int


def _filter_dataclass_kwargs(cls: type[Any], raw: dict[str, Any]) -> dict[str, Any]:
    allowed = {f.name for f in fields(cls)}
    return {k: v for k, v in raw.items() if k in allowed}


@dataclass
class BenchmarkRunRecord:
    """Complete 4-layer telemetry record for a single (task, config, trial) run."""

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
        raw_meta = dict(data["meta"])
        raw_corr = dict(data["correctness"])
        raw_eff = dict(data["efficiency"])
        raw_econ = dict(data["economics"])
        raw_hyg = dict(data["hygiene"])

        econ_kwargs = _filter_dataclass_kwargs(EconomicsMetrics, raw_econ)
        if "uncached_input_tokens" not in raw_econ:
            p_tok = int(econ_kwargs.get("prompt_tokens", 0) or 0)
            c_read = int(econ_kwargs.get("cache_read_tokens", 0) or 0)
            c_create = int(econ_kwargs.get("cache_creation_tokens", 0) or 0)
            econ_kwargs["uncached_input_tokens"] = max(0, p_tok - c_read - c_create)
        if "cache_hit_rate" not in raw_econ:
            p_tok = int(econ_kwargs.get("prompt_tokens", 0) or 0)
            c_read = int(econ_kwargs.get("cache_read_tokens", 0) or 0)
            econ_kwargs["cache_hit_rate"] = round(c_read / float(p_tok), 4) if p_tok > 0 else 0.0
        economics = EconomicsMetrics(**econ_kwargs)

        corr_kwargs = _filter_dataclass_kwargs(CorrectnessMetrics, raw_corr)
        if "failure_reason" not in raw_corr:
            if bool(corr_kwargs.get("pass_at_1", False)):
                corr_kwargs["failure_reason"] = "passed"
            elif economics.timed_out:
                corr_kwargs["failure_reason"] = "timeout"
            else:
                corr_kwargs["failure_reason"] = "test_failed"
        correctness = CorrectnessMetrics(**corr_kwargs)

        return cls(
            benchmark_run_id=str(data["benchmark_run_id"]),
            timestamp=str(data.get("timestamp", "")),
            meta=RunMeta(**_filter_dataclass_kwargs(RunMeta, raw_meta)),
            correctness=correctness,
            efficiency=EfficiencyMetrics(**_filter_dataclass_kwargs(EfficiencyMetrics, raw_eff)),
            economics=economics,
            hygiene=HygieneMetrics(**_filter_dataclass_kwargs(HygieneMetrics, raw_hyg)),
        )
