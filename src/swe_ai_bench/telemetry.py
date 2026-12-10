"""4-layer telemetry collection, log parsing, and cost/hygiene scoring functions."""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

from swe_ai_bench.adapters import _resolve_transcript_file, resolve_brain_dirs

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
    "opus-5-5": (4.00, 20.00),
    "opus-5.5": (4.00, 20.00),
    "sonnet-5-5": (2.00, 10.00),
    "sonnet-5.5": (2.00, 10.00),
    "haiku-5-5": (0.10, 0.50),
    "haiku-5.5": (0.10, 0.50),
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

_FILE_ARG_KEYS = (
    "Path",
    "AbsolutePath",
    "TargetFile",
    "SearchPath",
    "DirectoryPath",
    "file",
    "path",
)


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


def _is_safe_conversation_id(conv_id: Any) -> bool:
    if not isinstance(conv_id, str):
        return False
    cid = conv_id.strip()
    if not cid or cid in (".", "..") or "/" in cid or "\\" in cid or "\x00" in cid:
        return False
    return Path(cid).name == cid


def _strip_leading_dot_slash(path_str: str) -> str:
    p = path_str
    while p.startswith("./"):
        p = p[2:]
    return p


def _build_worktree_prefixes(worktree_path: str | Path | None) -> list[str]:
    if worktree_path is None:
        return []
    prefixes: list[str] = []
    raw_p = Path(worktree_path)
    candidates = [str(raw_p)]
    try:
        resolved_s = str(raw_p.resolve())
        if resolved_s not in candidates:
            candidates.append(resolved_s)
    except OSError:
        pass
    for c in candidates:
        c_norm = c.rstrip("/")
        if c_norm and c_norm not in prefixes:
            prefixes.append(c_norm)
    return prefixes


def _normalize_inspected_path(raw: str, worktree_prefixes: list[str]) -> str:
    clean = raw.strip().strip('"').strip()
    if not clean:
        return ""
    for prefix in worktree_prefixes:
        if clean == prefix or clean == prefix + "/":
            return ""
        if clean.startswith(prefix + "/"):
            clean = clean[len(prefix) + 1 :]
            break
    clean = _strip_leading_dot_slash(clean).rstrip("/")
    if not clean or clean == ".":
        return ""
    return clean


def parse_agent_telemetry(
    stdout: str,
    stderr: str,
    edited_files: list[str],
    relevant_files: list[str],
    model: str,
    prompt_text: str = "",
    transcript_path: str | Path | None = None,
    worktree_path: str | Path | None = None,
) -> dict[str, Any]:
    """Hybrid telemetry parser extracting Layer 2 & Layer 3 metrics from CLI JSON/text logs and transcripts."""
    combined = f"{stdout}\n{stderr}"
    worktree_prefixes = _build_worktree_prefixes(worktree_path)
    prompt_tokens = 0
    completion_tokens = 0
    total_turns = 0
    transcript_turns = 0
    transcript_in_tokens = 0
    transcript_out_tokens = 0
    patch_failures = 0
    errors_triggered = 0
    errors_resolved = 0

    inspected_set: set[str] = set()
    for ef in edited_files:
        norm_ef = _normalize_inspected_path(ef, worktree_prefixes)
        if norm_ef:
            inspected_set.add(norm_ef)

    stdout_transcript_paths: list[Path] = []

    def _consume_json_obj(obj: dict[str, Any]) -> None:
        nonlocal prompt_tokens, completion_tokens, total_turns
        nonlocal patch_failures, errors_triggered, errors_resolved

        if obj.get("type") in ("turn", "tool_use", "PLANNER_RESPONSE"):
            total_turns += 1
        file_ref = (
            obj.get("Path")
            or obj.get("file")
            or obj.get("path")
            or obj.get("TargetFile")
            or obj.get("AbsolutePath")
        )
        if isinstance(file_ref, str):
            norm_ref = _normalize_inspected_path(file_ref, worktree_prefixes)
            if norm_ref:
                inspected_set.add(norm_ref)

        status = str(obj.get("status", "")).lower()
        msg = str(obj.get("message", "")).lower()
        tool_name = str(obj.get("tool", "")).lower()
        if status == "error" or "error" in msg:
            errors_triggered += 1
            if any(k in tool_name or k in msg for k in ("replace", "patch", "edit", "diff")):
                patch_failures += 1
        elif status in ("ok", "done", "success") and errors_triggered > errors_resolved:
            errors_resolved += 1

        usage = obj.get("usage")
        if isinstance(usage, dict):
            prompt_tokens += int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
            completion_tokens += int(
                (usage.get("output_tokens") or usage.get("completion_tokens") or 0)
                + (usage.get("thinking_tokens") or 0)
            )
        for turn_key in ("turns", "num_turns"):
            if turn_key in obj and isinstance(obj[turn_key], int):
                total_turns = max(total_turns, obj[turn_key])

        conv_id = obj.get("conversation_id")
        if _is_safe_conversation_id(conv_id):
            cid = str(conv_id).strip()
            for bdir in resolve_brain_dirs():
                candidate = _resolve_transcript_file(bdir / cid)
                if candidate.exists():
                    stdout_transcript_paths.append(candidate)
                    break

    # 1. Try parsing whole stdout as a single compact or pretty-printed JSON dict first
    stdout_stripped = stdout.strip()
    whole_stdout_parsed = False
    if stdout_stripped.startswith("{") and stdout_stripped.endswith("}"):
        try:
            whole_obj = json.loads(stdout_stripped)
            if isinstance(whole_obj, dict):
                _consume_json_obj(whole_obj)
                whole_stdout_parsed = True
        except json.JSONDecodeError:
            whole_stdout_parsed = False

    scan_text = stderr if whole_stdout_parsed else combined
    for raw_line in scan_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("{") and line.endswith("}"):
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    _consume_json_obj(obj)
            except json.JSONDecodeError:
                pass

    # 2. Parse linked transcripts (stdout conversation_id preferred; fallback to transcript_path if none found)
    transcripts_to_parse: list[Path] = list(stdout_transcript_paths)
    if not transcripts_to_parse and transcript_path is not None:
        fallback_p = Path(transcript_path)
        if fallback_p.exists():
            transcripts_to_parse.append(fallback_p)

    parsed_transcripts: set[Path] = set()
    for t_path in transcripts_to_parse:
        try:
            resolved_t = t_path.resolve()
        except OSError:
            resolved_t = t_path
        if resolved_t in parsed_transcripts or not t_path.exists():
            continue
        parsed_transcripts.add(resolved_t)
        try:
            raw_lines = t_path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for t_line in raw_lines:
            if not t_line.strip():
                continue
            try:
                t_obj = json.loads(t_line)
            except json.JSONDecodeError:
                continue
            if not isinstance(t_obj, dict):
                continue

            if t_obj.get("type") == "PLANNER_RESPONSE":
                transcript_turns += 1

            t_in = int(t_obj.get("input_tokens") or t_obj.get("prompt_tokens") or 0)
            t_out = int(
                (t_obj.get("output_tokens") or t_obj.get("completion_tokens") or 0)
                + (t_obj.get("thinking_tokens") or 0)
            )
            if t_in == 0 and t_out == 0 and isinstance(t_obj.get("usage"), dict):
                t_usage = t_obj["usage"]
                t_in = int(t_usage.get("input_tokens") or t_usage.get("prompt_tokens") or 0)
                t_out = int(
                    (t_usage.get("output_tokens") or t_usage.get("completion_tokens") or 0)
                    + (t_usage.get("thinking_tokens") or 0)
                )
            transcript_in_tokens += t_in
            transcript_out_tokens += t_out

            for tc in t_obj.get("tool_calls") or []:
                if isinstance(tc, dict):
                    args = tc.get("arguments") or tc.get("args") or {}
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except json.JSONDecodeError:
                            args = {}
                    if isinstance(args, dict):
                        for fk in _FILE_ARG_KEYS:
                            fv = args.get(fk)
                            if isinstance(fv, str):
                                norm_fv = _normalize_inspected_path(fv, worktree_prefixes)
                                if norm_fv:
                                    inspected_set.add(norm_fv)

            t_status = str(t_obj.get("status", "")).upper()
            if t_status == "ERROR":
                errors_triggered += 1
                t_lower = t_line.lower()
                if any(k in t_lower for k in ("replace", "edit", "patch", "write_file")):
                    patch_failures += 1
            elif t_status == "DONE" and errors_triggered > errors_resolved:
                errors_resolved += 1

    # 3. Token fallback precedence: stdout JSON -> transcript sums -> regex -> heuristic floor
    if prompt_tokens == 0 and transcript_in_tokens > 0:
        prompt_tokens = transcript_in_tokens
    if completion_tokens == 0 and transcript_out_tokens > 0:
        completion_tokens = transcript_out_tokens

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

    if prompt_tokens == 0:
        prompt_tokens = max(250, (len(prompt_text) + len(combined)) // 4)
    if completion_tokens == 0:
        completion_tokens = max(80, len(stdout) // 4)

    total_turns = max(total_turns, transcript_turns)
    if total_turns == 0:
        total_turns = max(1, len(edited_files) or 1)

    # Deduplicate remaining absolute paths that mirror a relative path already in inspected_set
    rel_entries = {p for p in inspected_set if not p.startswith("/")}
    deduped_inspected: set[str] = set(rel_entries)
    for p in inspected_set:
        if p.startswith("/"):
            if any(p.endswith("/" + rel) for rel in rel_entries):
                continue
            deduped_inspected.add(p)

    files_inspected = max(len(deduped_inspected), len(edited_files))
    relevant_norm = {
        _normalize_inspected_path(p, worktree_prefixes)
        for p in (relevant_files or edited_files)
    }
    relevant_norm.discard("")
    matched_relevant = sum(
        1
        for f in deduped_inspected
        if f in relevant_norm or any(f.endswith("/" + r) for r in relevant_norm)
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
