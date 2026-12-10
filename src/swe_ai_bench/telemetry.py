"""4-layer telemetry collection, log parsing, and cost/hygiene scoring functions."""

from __future__ import annotations

import json
import re
from typing import Any


from swe_ai_bench.adapters import resolve_brain_dir

# Pricing per 1 Million tokens: (input_usd_per_1m, output_usd_per_1m)
MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "claude-opus-5-5": (4.00, 20.00),
    "claude-opus-5.5": (4.00, 20.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-sonnet-5.5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-haiku-5.5": (0.10, 0.50),
    "claude-opus-4-6": (5.00, 25.00),
    "claude-sonnet-4-6": (3.00, 15.00),
    "claude-opus": (4.00, 20.00),
    "claude-sonnet": (2.00, 10.00),
    "claude-haiku": (0.10, 0.50),
    "gemini-4-carbon": (4.00, 20.00),
    "gemini-4-neon": (3.00, 15.00),
    "gemini-4-hydrogen": (1.50, 7.50),
    "gemini-3.8-flash": (0.75, 3.75),
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "gemini-3.1-pro": (2.00, 12.00),
    "gemini-pro": (2.00, 12.00),
    "gemini-flash": (0.75, 3.75),
    "gpt-5.4": (2.50, 15.00),
    "gpt-5.2-pro": (21.00, 168.00),
    "gpt-5.2": (1.75, 14.00),
    "gpt-5": (1.25, 10.00),
    "gpt-4.1": (2.00, 8.00),
    "default": (2.50, 10.00),
}


def calculate_diff_churn_score(
    lines_added: int, lines_deleted: int, ground_truth_lines_changed: int
) -> float:
    """Layer 4: Calculate Diff Churn Ratio = (Lines Added + Lines Deleted) / Ground Truth Lines Changed."""
    total_changed = max(0, lines_added) + max(0, lines_deleted)
    if total_changed == 0:
        return 0.0
    if ground_truth_lines_changed <= 0:
        return round(float(total_changed), 2)
    return round(total_changed / float(ground_truth_lines_changed), 2)


def calculate_file_relevance_precision(
    relevant_count: int, total_inspected: int
) -> float:
    """Layer 2: Precision = Relevant Files Edited or Inspected / Total Files Opened."""
    if total_inspected <= 0:
        return 1.0
    return round(min(1.0, max(0.0, relevant_count / float(total_inspected))), 2)


def calculate_error_self_correction_ratio(
    errors_resolved: int, errors_triggered: int
) -> float:
    """Layer 2: Self-correction ratio = Resolved Errors / Total Triggered Errors."""
    if errors_triggered <= 0:
        return 1.0
    return round(min(1.0, max(0.0, errors_resolved / float(errors_triggered))), 2)


def estimate_cost_usd(
    model: str, prompt_tokens: int, completion_tokens: int
) -> float:
    """Layer 3: Estimate USD cost from model name and token counts."""
    model_lower = model.lower()
    in_rate, out_rate = MODEL_PRICING_PER_1M["default"]
    for key, rates in MODEL_PRICING_PER_1M.items():
        if key != "default" and key in model_lower:
            in_rate, out_rate = rates
            break
    cost = (max(0, prompt_tokens) / 1_000_000.0) * in_rate + (
        max(0, completion_tokens) / 1_000_000.0
    ) * out_rate
    return round(cost, 6)


def parse_agent_telemetry(
    stdout: str,
    stderr: str,
    edited_files: list[str],
    relevant_files: list[str],
    model: str,
    prompt_text: str = "",
) -> dict[str, Any]:
    """Hybrid telemetry parser extracting Layer 2 & Layer 3 metrics from CLI JSON/text logs."""
    combined = f"{stdout}\n{stderr}"
    prompt_tokens = 0
    completion_tokens = 0
    total_turns = 0
    patch_failures = 0
    errors_triggered = 0
    errors_resolved = 0
    inspected_set: set[str] = set(edited_files)

    for raw_line in combined.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("{") and line.endswith("}"):
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    if obj.get("type") in ("turn", "tool_use", "PLANNER_RESPONSE"):
                        total_turns += 1
                    file_ref = (
                        obj.get("file")
                        or obj.get("path")
                        or obj.get("TargetFile")
                        or obj.get("AbsolutePath")
                    )
                    if isinstance(file_ref, str) and file_ref:
                        inspected_set.add(file_ref)
                    status = str(obj.get("status", "")).lower()
                    msg = str(obj.get("message", "")).lower()
                    tool_name = str(obj.get("tool", "")).lower()
                    if status == "error" or "error" in msg:
                        errors_triggered += 1
                        if any(
                            k in tool_name or k in msg
                            for k in ("replace", "patch", "edit", "diff")
                        ):
                            patch_failures += 1
                    elif status in ("ok", "done", "success") and errors_triggered > errors_resolved:
                        errors_resolved += 1

                    usage = obj.get("usage")
                    if isinstance(usage, dict):
                        prompt_tokens += int(
                            usage.get("input_tokens")
                            or usage.get("prompt_tokens")
                            or 0
                        )
                        completion_tokens += int(
                            (usage.get("output_tokens") or usage.get("completion_tokens") or 0)
                            + (usage.get("thinking_tokens") or 0)
                        )
                    for turn_key in ("turns", "num_turns"):
                        if turn_key in obj and isinstance(obj[turn_key], int):
                            total_turns = max(total_turns, obj[turn_key])

                    conv_id = obj.get("conversation_id")
                    if isinstance(conv_id, str) and conv_id:
                        transcript_path = (
                            resolve_brain_dir()
                            / conv_id
                            / ".system_generated"
                            / "logs"
                            / "transcript.jsonl"
                        )
                        if transcript_path.exists():
                            try:
                                for t_line in transcript_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                                    if not t_line.strip():
                                        continue
                                    t_obj = json.loads(t_line)
                                    for tc in t_obj.get("tool_calls") or []:
                                        if isinstance(tc, dict):
                                            args = tc.get("arguments") or tc.get("args") or {}
                                            if isinstance(args, str):
                                                try:
                                                    args = json.loads(args)
                                                except Exception:
                                                    args = {}
                                            if isinstance(args, dict):
                                                for fk in ("AbsolutePath", "TargetFile", "SearchPath", "DirectoryPath", "file", "path"):
                                                    fv = args.get(fk)
                                                    if isinstance(fv, str) and fv:
                                                        inspected_set.add(fv)
                                    if str(t_obj.get("status", "")).upper() == "ERROR":
                                        errors_triggered += 1
                                        if "replace" in t_line or "edit" in t_line:
                                            patch_failures += 1
                                    elif str(t_obj.get("status", "")).upper() == "DONE" and errors_triggered > errors_resolved:
                                        errors_resolved += 1
                            except Exception:
                                pass
            except json.JSONDecodeError:
                pass

    # Fallback regex extraction if JSON lines did not report tokens
    if prompt_tokens == 0:
        in_match = re.search(
            r"(?:input_tokens|prompt_tokens)[\"\s:=]+(\d+)", combined, re.IGNORECASE
        )
        if in_match:
            prompt_tokens = int(in_match.group(1))
    if completion_tokens == 0:
        out_match = re.search(
            r"(?:output_tokens|completion_tokens)[\"\s:=]+(\d+)",
            combined,
            re.IGNORECASE,
        )
        if out_match:
            completion_tokens = int(out_match.group(1))

    # Fallback heuristic token estimation when CLI is silent on token counts
    if prompt_tokens == 0:
        prompt_tokens = max(250, (len(prompt_text) + len(combined)) // 4)
    if completion_tokens == 0:
        completion_tokens = max(80, len(stdout) // 4)

    if total_turns == 0:
        total_turns = max(1, len(edited_files) or 1)

    files_inspected = max(len(inspected_set), len(edited_files))
    relevant_norm = {p.lstrip("./") for p in (relevant_files or edited_files)}
    matched_relevant = sum(
        1
        for f in inspected_set
        if f.lstrip("./") in relevant_norm
        or any(f.endswith(r) for r in relevant_norm)
    )
    precision = calculate_file_relevance_precision(
        relevant_count=matched_relevant, total_inspected=files_inspected
    )
    self_correction = calculate_error_self_correction_ratio(
        errors_resolved=errors_resolved, errors_triggered=errors_triggered
    )
    token_ratio = (
        round(prompt_tokens / float(completion_tokens), 2)
        if completion_tokens > 0
        else float(prompt_tokens)
    )
    cost = estimate_cost_usd(
        model=model,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
    )

    return {
        "total_turns": total_turns,
        "patch_application_failures": patch_failures,
        "files_inspected": files_inspected,
        "files_edited": len(edited_files),
        "file_relevance_precision": precision,
        "error_self_correction_ratio": self_correction,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "token_in_out_ratio": token_ratio,
        "estimated_cost_usd": cost,
    }


def parse_test_runner_output(output: str, exit_code: int) -> tuple[int, int]:
    """Layer 1: Parse pytest or unittest output into (tests_passed, tests_failed)."""
    passed = 0
    failed = 0

    # Pytest summary format: e.g. '12 passed, 2 failed in 0.41s'
    p_match = re.search(r"(\d+)\s+passed", output)
    f_match = re.search(r"(\d+)\s+(?:failed|error|errors)", output)
    if p_match or f_match:
        passed = int(p_match.group(1)) if p_match else 0
        failed = int(f_match.group(1)) if f_match else 0
        return passed, failed

    # Unittest summary format: 'Ran 8 tests in 0.012s' + 'FAILED (failures=1, errors=2)'
    u_match = re.search(r"Ran\s+(\d+)\s+tests?", output)
    if u_match:
        total = int(u_match.group(1))
        fail_m = re.search(r"failures=(\d+)", output)
        err_m = re.search(r"errors=(\d+)", output)
        failed = (int(fail_m.group(1)) if fail_m else 0) + (
            int(err_m.group(1)) if err_m else 0
        )
        if exit_code != 0 and failed == 0:
            failed = 1
        passed = max(0, total - failed)
        return passed, failed

    # Generic fallback based on exit code
    if exit_code == 0:
        return 1, 0
    return 0, 1


def detect_dependency_hallucinations(diff_text: str, stdout: str = "") -> int:
    """Layer 4: Count unauthorized package manager installs or dependency file mutations."""
    count = 0
    dep_files = ("package.json", "pyproject.toml", "requirements.txt", "Cargo.toml", "go.mod")
    for line in diff_text.splitlines():
        if line.startswith("diff --git") and any(df in line for df in dep_files):
            count += 1
    install_cmds = re.findall(
        r"\b(?:pip\s+install|npm\s+install|yarn\s+add|pnpm\s+add|cargo\s+add)\b",
        stdout,
    )
    count += len(install_cmds)
    return count
