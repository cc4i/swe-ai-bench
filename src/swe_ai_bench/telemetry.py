"""4-layer telemetry collection, prompt-cache accounting, polyglot test parsing, and cost/hygiene scoring."""

from __future__ import annotations

import json
import math
from pathlib import Path
import re
from typing import Any
import xml.etree.ElementTree as ET

from swe_ai_bench.adapters import _resolve_transcript_file, resolve_brain_dirs
from swe_ai_bench.models import normalize_canonical_model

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

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_HOOK_DENIAL_RE = re.compile(
    r"(?:tool call denied by pre-tool hook|blocked by (?:pre-tool|sdlc|policy) hook|"
    r"pretooluse[^\n]*denied|sdlc policy violation)",
    re.IGNORECASE,
)


def is_telemetry_measured(source: str) -> bool:
    """Return True if token telemetry comes from a measured/legacy source (not heuristic or missing)."""
    return source not in ("estimated", "missing")


def _safe_nonneg_int(val: Any) -> int:
    if isinstance(val, bool) or val is None:
        return 0
    if isinstance(val, int):
        return max(0, val)
    if isinstance(val, float) and math.isfinite(val):
        return max(0, int(val))
    if isinstance(val, str) and val.strip().isdigit():
        return int(val.strip())
    return 0


def _safe_nonneg_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        fval = float(val)
        if math.isfinite(fval) and fval >= 0.0:
            return fval
    return None


def _default_cache_multipliers(model_key: str) -> tuple[float, float]:
    key_l = model_key.strip().lower()
    if any(key_l.startswith(pref) for pref in ("claude", "opus", "sonnet", "haiku")):
        return (0.10, 1.25)
    if key_l.startswith("gpt-4.1"):
        return (0.25, 1.00)
    return (0.10, 1.00)


def _match_catalog_key(model: str, catalog_keys: list[str]) -> str | None:
    model_l = model.strip().lower()
    canon_l = normalize_canonical_model(model)
    lower_map = {k.strip().lower(): k for k in catalog_keys if k.strip().lower() != "default"}
    if model_l in lower_map:
        return lower_map[model_l]
    if canon_l in lower_map:
        return lower_map[canon_l]
    matches = [
        (len(kl), orig_k)
        for kl, orig_k in lower_map.items()
        if kl and (kl in model_l or kl in canon_l)
    ]
    if matches:
        matches.sort(key=lambda item: (-item[0], item[1]))
        return matches[0][1]
    return None


def _expand_pricing_dict(model_key: str, entry: dict[str, float]) -> tuple[float, float, float, float]:
    in_rate = float(entry["input"])
    out_rate = float(entry["output"])
    cr_mult, cw_mult = _default_cache_multipliers(model_key)
    cache_read = float(entry["cache_read"]) if "cache_read" in entry else round(in_rate * cr_mult, 6)
    cache_write = float(entry["cache_write"]) if "cache_write" in entry else round(in_rate * cw_mult, 6)
    return (in_rate, out_rate, cache_read, cache_write)


def resolve_model_pricing(
    model: str,
    pricing_override: dict[str, float] | None = None,
    custom_pricing_catalog: dict[str, dict[str, float]] | None = None,
) -> tuple[float, float, float, float, str]:
    """Resolve (input, output, cache_read, cache_write, rate_source) USD per 1M tokens."""
    if pricing_override is not None:
        in_r, out_r, cr_r, cw_r = _expand_pricing_dict(model, pricing_override)
        return (in_r, out_r, cr_r, cw_r, "custom_pricing")

    if custom_pricing_catalog:
        matched_custom = _match_catalog_key(model, list(custom_pricing_catalog.keys()))
        if matched_custom is not None:
            in_r, out_r, cr_r, cw_r = _expand_pricing_dict(
                matched_custom, custom_pricing_catalog[matched_custom]
            )
            return (in_r, out_r, cr_r, cw_r, "custom_pricing")

    matched_builtin = _match_catalog_key(model, list(MODEL_PRICING_PER_1M.keys()))
    key_used = matched_builtin if matched_builtin is not None else "default"
    in_rate, out_rate = MODEL_PRICING_PER_1M[key_used]
    cr_mult, cw_mult = _default_cache_multipliers(key_used if matched_builtin else model)
    return (
        in_rate,
        out_rate,
        round(in_rate * cr_mult, 6),
        round(in_rate * cw_mult, 6),
        "pricing_table",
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
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    *,
    cache_read_tokens: int = 0,
    cache_creation_tokens: int = 0,
    uncached_input_tokens: int | None = None,
    pricing_override: dict[str, float] | None = None,
    custom_pricing_catalog: dict[str, dict[str, float]] | None = None,
) -> float:
    """Layer 3: Estimate cache-aware USD cost from model name and token counts."""
    in_rate, out_rate, cr_rate, cw_rate, _src = resolve_model_pricing(
        model,
        pricing_override=pricing_override,
        custom_pricing_catalog=custom_pricing_catalog,
    )
    c_read = max(0, cache_read_tokens)
    c_create = max(0, cache_creation_tokens)
    if uncached_input_tokens is None:
        uncached = max(0, max(0, prompt_tokens) - c_read - c_create)
    else:
        uncached = max(0, uncached_input_tokens)
    comp = max(0, completion_tokens)
    cost = (
        (uncached / 1_000_000.0) * in_rate
        + (c_read / 1_000_000.0) * cr_rate
        + (c_create / 1_000_000.0) * cw_rate
        + (comp / 1_000_000.0) * out_rate
    )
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


def _extract_usage_from_mapping(src: dict[str, Any]) -> tuple[int, int, int, int, bool]:
    """Extract normalized (uncached_in, cache_read, cache_create, out_and_thinking, has_usage)."""
    raw_in = _safe_nonneg_int(src.get("input_tokens") or src.get("prompt_tokens"))
    raw_out = _safe_nonneg_int(src.get("output_tokens") or src.get("completion_tokens")) + _safe_nonneg_int(
        src.get("thinking_tokens")
    )
    disjoint_read = _safe_nonneg_int(src.get("cache_read_tokens") or src.get("cache_read_input_tokens"))
    disjoint_create = _safe_nonneg_int(
        src.get("cache_creation_tokens") or src.get("cache_creation_input_tokens")
    )

    details_cached = 0
    for details_key in ("prompt_tokens_details", "input_tokens_details"):
        details = src.get(details_key)
        if isinstance(details, dict):
            details_cached = _safe_nonneg_int(details.get("cached_tokens"))
            if details_cached > 0:
                break
    subset_read = _safe_nonneg_int(
        src.get("cached_input_tokens") or src.get("cached_content_token_count") or details_cached
    )

    has_usage = (raw_in + raw_out + disjoint_read + disjoint_create + subset_read) > 0
    if not has_usage:
        return (0, 0, 0, 0, False)

    if disjoint_read > 0 or disjoint_create > 0:
        return (raw_in, disjoint_read, disjoint_create, raw_out, True)
    if subset_read > 0:
        c_read = min(raw_in, subset_read) if raw_in > 0 else subset_read
        uncached = max(0, raw_in - c_read)
        return (uncached, c_read, 0, raw_out, True)
    return (raw_in, 0, 0, raw_out, True)


def parse_agent_telemetry(
    stdout: str,
    stderr: str,
    edited_files: list[str],
    relevant_files: list[str],
    model: str,
    prompt_text: str = "",
    transcript_path: str | Path | None = None,
    worktree_path: str | Path | None = None,
    *,
    tool_exit_code: int = 0,
    pricing_override: dict[str, float] | None = None,
    custom_pricing_catalog: dict[str, dict[str, float]] | None = None,
) -> dict[str, Any]:
    """Hybrid telemetry parser extracting Layer 2 & Layer 3 metrics with prompt-cache normalization."""
    combined = f"{stdout}\n{stderr}"
    worktree_prefixes = _build_worktree_prefixes(worktree_path)

    s_uncached = 0
    s_cache_read = 0
    s_cache_create = 0
    s_out = 0
    s_has_usage = False

    t_uncached = 0
    t_cache_read = 0
    t_cache_create = 0
    t_out = 0
    t_has_usage = False

    provider_total_cost: float | None = None
    provider_step_cost_sum = 0.0
    has_step_cost = False

    total_turns = 0
    transcript_turns = 0
    patch_failures = 0
    errors_triggered = 0
    errors_resolved = 0
    transcript_hook_denials = 0

    inspected_set: set[str] = set()
    for ef in edited_files:
        norm_ef = _normalize_inspected_path(ef, worktree_prefixes)
        if norm_ef:
            inspected_set.add(norm_ef)

    stdout_transcript_paths: list[Path] = []

    def _consume_json_obj(obj: dict[str, Any]) -> None:
        nonlocal s_uncached, s_cache_read, s_cache_create, s_out, s_has_usage
        nonlocal provider_total_cost, provider_step_cost_sum, has_step_cost
        nonlocal total_turns, patch_failures, errors_triggered, errors_resolved

        if obj.get("type") in ("turn", "tool_use", "PLANNER_RESPONSE", "turn.completed"):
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
            u_in, u_cr, u_cw, u_out, has_u = _extract_usage_from_mapping(usage)
            if has_u:
                s_uncached += u_in
                s_cache_read += u_cr
                s_cache_create += u_cw
                s_out += u_out
                s_has_usage = True
        else:
            u_in, u_cr, u_cw, u_out, has_u = _extract_usage_from_mapping(obj)
            if has_u:
                s_uncached += u_in
                s_cache_read += u_cr
                s_cache_create += u_cw
                s_out += u_out
                s_has_usage = True

        tc_usd = _safe_nonneg_float(obj.get("total_cost_usd"))
        if tc_usd is not None:
            provider_total_cost = tc_usd
        else:
            step_cost = _safe_nonneg_float(obj.get("cost_usd"))
            if step_cost is not None:
                provider_step_cost_sum += step_cost
                has_step_cost = True

        for turn_key in ("turns", "num_turns"):
            val = obj.get(turn_key)
            if isinstance(val, int) and not isinstance(val, bool):
                total_turns = max(total_turns, val)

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

            u_in, u_cr, u_cw, u_out, has_u = _extract_usage_from_mapping(t_obj)
            if not has_u and isinstance(t_obj.get("usage"), dict):
                u_in, u_cr, u_cw, u_out, has_u = _extract_usage_from_mapping(t_obj["usage"])
            if has_u:
                t_uncached += u_in
                t_cache_read += u_cr
                t_cache_create += u_cw
                t_out += u_out
                t_has_usage = True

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
            t_type = str(t_obj.get("type", "")).upper()
            t_content = str(t_obj.get("content") or "")
            if t_type not in ("PLANNER_RESPONSE", "USER_INPUT") and _HOOK_DENIAL_RE.search(t_content):
                transcript_hook_denials += 1
            if t_status == "ERROR":
                errors_triggered += 1
                t_lower = t_line.lower()
                if any(k in t_lower for k in ("replace", "edit", "patch", "write_file")):
                    patch_failures += 1
            elif t_status == "DONE" and errors_triggered > errors_resolved:
                errors_resolved += 1

    if parsed_transcripts:
        hook_denials = transcript_hook_denials
    else:
        denial_scan = stderr if whole_stdout_parsed else f"{stderr}\n{stdout}"
        hook_denials = sum(
            1 for ln in denial_scan.splitlines() if ln.strip() and _HOOK_DENIAL_RE.search(ln)
        )

    # 3. Exclusive stdout-vs-transcript merge & telemetry provenance
    uncached_input_tokens = 0
    cache_read_tokens = 0
    cache_creation_tokens = 0
    completion_tokens = 0
    telemetry_source = "estimated"

    if tool_exit_code == 127:
        telemetry_source = "missing"
    elif s_has_usage and s_cache_read > 0:
        uncached_input_tokens = s_uncached
        cache_read_tokens = s_cache_read
        cache_creation_tokens = s_cache_create
        completion_tokens = s_out
        telemetry_source = "native"
    elif s_has_usage and s_cache_read == 0 and t_has_usage and t_cache_read > 0:
        uncached_input_tokens = t_uncached
        cache_read_tokens = t_cache_read
        cache_creation_tokens = t_cache_create
        completion_tokens = max(t_out, s_out)
        telemetry_source = "transcript"
    elif s_has_usage:
        uncached_input_tokens = s_uncached
        cache_read_tokens = s_cache_read
        cache_creation_tokens = s_cache_create
        completion_tokens = s_out
        telemetry_source = "native"
    elif t_has_usage:
        uncached_input_tokens = t_uncached
        cache_read_tokens = t_cache_read
        cache_creation_tokens = t_cache_create
        completion_tokens = t_out
        telemetry_source = "transcript"
    else:
        in_match = re.search(
            r"(?:input_tokens|prompt_tokens)[\"\s:=]+(\d+)", combined, re.IGNORECASE
        )
        out_match = re.search(
            r"(?:output_tokens|completion_tokens)[\"\s:=]+(\d+)",
            combined,
            re.IGNORECASE,
        )
        if in_match or out_match:
            uncached_input_tokens = int(in_match.group(1)) if in_match else 0
            completion_tokens = int(out_match.group(1)) if out_match else 0
            telemetry_source = "regex"
        else:
            uncached_input_tokens = max(250, (len(prompt_text) + len(combined)) // 4)
            completion_tokens = max(80, len(stdout) // 4)
            telemetry_source = "estimated"

    prompt_tokens = uncached_input_tokens + cache_read_tokens + cache_creation_tokens
    cache_hit_rate = round(cache_read_tokens / float(prompt_tokens), 4) if prompt_tokens > 0 else 0.0

    total_turns = max(total_turns, transcript_turns)
    if total_turns == 0:
        total_turns = 0 if tool_exit_code == 127 else max(1, len(edited_files) or 1)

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

    provider_cost_usd = (
        provider_total_cost
        if provider_total_cost is not None
        else (provider_step_cost_sum if has_step_cost else None)
    )
    _in_r, _out_r, _cr_r, _cw_r, resolved_rate_source = resolve_model_pricing(
        model,
        pricing_override=pricing_override,
        custom_pricing_catalog=custom_pricing_catalog,
    )

    if telemetry_source == "missing":
        cost = 0.0
        cost_source = "missing"
    elif telemetry_source == "estimated":
        cost = estimate_cost_usd(
            model=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_creation_tokens=cache_creation_tokens,
            uncached_input_tokens=uncached_input_tokens,
            pricing_override=pricing_override,
            custom_pricing_catalog=custom_pricing_catalog,
        )
        cost_source = "estimated"
    elif resolved_rate_source == "custom_pricing":
        cost = estimate_cost_usd(
            model=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_creation_tokens=cache_creation_tokens,
            uncached_input_tokens=uncached_input_tokens,
            pricing_override=pricing_override,
            custom_pricing_catalog=custom_pricing_catalog,
        )
        cost_source = "custom_pricing"
    elif provider_cost_usd is not None:
        cost = round(provider_cost_usd, 6)
        cost_source = "provider"
    else:
        cost = estimate_cost_usd(
            model=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_creation_tokens=cache_creation_tokens,
            uncached_input_tokens=uncached_input_tokens,
        )
        cost_source = "pricing_table"

    return {
        "total_turns": total_turns,
        "patch_application_failures": patch_failures,
        "files_inspected": files_inspected,
        "files_edited": len(edited_files),
        "file_relevance_precision": precision,
        "error_self_correction_ratio": self_correction,
        "hook_denials": hook_denials,
        "prompt_tokens": prompt_tokens,
        "uncached_input_tokens": uncached_input_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_creation_tokens": cache_creation_tokens,
        "cache_hit_rate": cache_hit_rate,
        "completion_tokens": completion_tokens,
        "token_in_out_ratio": token_ratio,
        "estimated_cost_usd": cost,
        "telemetry_source": telemetry_source,
        "cost_source": cost_source,
    }


def detect_verification_env_error(output: str, exit_code: int) -> str:
    """Return a reason when a test command failed for environment reasons rather than test outcomes."""
    if exit_code in (126, 127):
        return "test command not executable"
    if "_pytest.outcomes.Exit" in output:
        return "test session aborted by pytest.exit"
    if "INTERNALERROR>" in output:
        return "test runner internal error"
    return ""


def _strip_trailing_duration(name: str) -> str:
    cleaned = re.sub(r"\s*\(\d+(?:\.\d+)?\s*(?:ms|s|m|ns|µs|us)\)\s*$", "", name.strip())
    cleaned = re.sub(r"\s*\[\s*\d+%\s*\]\s*$", "", cleaned)
    return cleaned.strip()


def _apply_nonzero_exit_floor(details: dict[str, Any], exit_code: int) -> dict[str, Any]:
    if exit_code != 0 and details["tests_failed"] == 0:
        details["tests_failed"] = 1
    details["passed_tests"] = sorted(set(details["passed_tests"]))
    details["failed_tests"] = sorted(set(details["failed_tests"]))
    return details


def _try_parse_junit_xml(clean: str) -> dict[str, Any] | None:
    stripped = clean.strip()
    if not (
        stripped.startswith("<?xml")
        or stripped.startswith("<testsuite")
        or stripped.startswith("<testsuites")
    ):
        return None
    try:
        root = ET.fromstring(stripped)
    except ET.ParseError:
        return None
    root_tag = root.tag.split("}")[-1] if "}" in root.tag else root.tag
    if root_tag not in ("testsuite", "testsuites"):
        return None
    passed_tests: list[str] = []
    failed_tests: list[str] = []
    for tc in root.iter():
        tag = tc.tag.split("}")[-1] if "}" in tc.tag else tc.tag
        if tag != "testcase":
            continue
        classname = (tc.attrib.get("classname") or "").strip()
        name = (tc.attrib.get("name") or "").strip()
        node_id = f"{classname}::{name}" if classname and name else (name or classname)
        child_tags = {c.tag.split("}")[-1] if "}" in c.tag else c.tag for c in tc}
        if "skipped" in child_tags:
            continue
        if "failure" in child_tags or "error" in child_tags:
            if node_id:
                failed_tests.append(node_id)
        else:
            if node_id:
                passed_tests.append(node_id)
    return {
        "framework": "junit_xml",
        "tests_passed": len(passed_tests),
        "tests_failed": len(failed_tests),
        "passed_tests": passed_tests,
        "failed_tests": failed_tests,
    }


def _try_parse_go_test(clean: str) -> dict[str, Any] | None:
    passed_tests: list[str] = []
    failed_tests: list[str] = []
    saw_go_json = False
    for raw_ln in clean.splitlines():
        ln = raw_ln.strip()
        if ln.startswith("{") and ln.endswith("}"):
            try:
                obj = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and "Action" in obj and ("Package" in obj or "Test" in obj):
                saw_go_json = True
                test_name = obj.get("Test")
                if not isinstance(test_name, str) or not test_name.strip():
                    continue
                pkg = str(obj.get("Package") or "").strip()
                node_id = f"{pkg}::{test_name.strip()}" if pkg else test_name.strip()
                action = str(obj.get("Action") or "").lower()
                if action == "pass":
                    passed_tests.append(node_id)
                elif action == "fail":
                    failed_tests.append(node_id)
    if saw_go_json:
        return {
            "framework": "go_test",
            "tests_passed": len(set(passed_tests)),
            "tests_failed": len(set(failed_tests)),
            "passed_tests": passed_tests,
            "failed_tests": failed_tests,
        }

    go_v_re = re.compile(r"^\s*---\s+(PASS|FAIL):\s+(\S+)(?:\s+\([^)]*\))?\s*$")
    for raw_ln in clean.splitlines():
        m = go_v_re.match(raw_ln)
        if m:
            outcome, name = m.group(1), _strip_trailing_duration(m.group(2))
            if outcome == "PASS":
                passed_tests.append(name)
            else:
                failed_tests.append(name)
    if passed_tests or failed_tests:
        return {
            "framework": "go_test",
            "tests_passed": len(set(passed_tests)),
            "tests_failed": len(set(failed_tests)),
            "passed_tests": passed_tests,
            "failed_tests": failed_tests,
        }
    return None


def _try_parse_cargo_test(clean: str) -> dict[str, Any] | None:
    passed_tests: list[str] = []
    failed_tests: list[str] = []
    line_re = re.compile(r"^test\s+(\S+)\s+\.\.\.\s+(ok|FAILED)\s*$")
    summary_re = re.compile(
        r"test result:\s+(?:ok|FAILED)\.\s+(\d+)\s+passed;\s+(\d+)\s+failed;"
    )
    for raw_ln in clean.splitlines():
        m = line_re.match(raw_ln.strip())
        if m:
            if m.group(2) == "ok":
                passed_tests.append(m.group(1))
            else:
                failed_tests.append(m.group(1))
    summary_matches = summary_re.findall(clean)
    if not summary_matches and not passed_tests and not failed_tests:
        return None
    if summary_matches:
        total_passed = sum(int(p) for p, _ in summary_matches)
        total_failed = sum(int(f) for _, f in summary_matches)
    else:
        total_passed = len(set(passed_tests))
        total_failed = len(set(failed_tests))
    return {
        "framework": "cargo_test",
        "tests_passed": total_passed,
        "tests_failed": total_failed,
        "passed_tests": passed_tests,
        "failed_tests": failed_tests,
    }


def _try_parse_vitest_or_jest(clean: str) -> dict[str, Any] | None:
    tests_line: str | None = None
    is_jest = False
    is_vitest = False
    for raw_ln in clean.splitlines():
        stripped = raw_ln.strip()
        if stripped.startswith("Test Suites:"):
            is_jest = True
            continue
        if stripped.startswith("Test Files"):
            is_vitest = True
            continue
        if re.match(r"^Tests(?::|\s{2,})", stripped):
            tests_line = stripped
            if stripped.startswith("Tests:"):
                is_jest = True
            else:
                is_vitest = True
    if tests_line is None:
        return None

    p_m = re.search(r"(\d+)\s+passed", tests_line)
    f_m = re.search(r"(\d+)\s+failed", tests_line)
    if not p_m and not f_m:
        return None
    total_passed = int(p_m.group(1)) if p_m else 0
    total_failed = int(f_m.group(1)) if f_m else 0

    passed_tests: list[str] = []
    failed_tests: list[str] = []
    for raw_ln in clean.splitlines():
        m_pass = re.match(r"^\s*[✓✔√]\s+(.+?)\s*$", raw_ln)
        if m_pass:
            node = _strip_trailing_duration(m_pass.group(1))
            if node:
                passed_tests.append(node)
            continue
        m_fail = re.match(r"^\s*[×✕✗✘]\s+(.+?)\s*$", raw_ln)
        if m_fail:
            node = _strip_trailing_duration(m_fail.group(1))
            if node:
                failed_tests.append(node)

    framework = "jest" if (is_jest and not is_vitest) else "vitest"
    return {
        "framework": framework,
        "tests_passed": total_passed,
        "tests_failed": total_failed,
        "passed_tests": passed_tests,
        "failed_tests": failed_tests,
    }


def _try_parse_pytest(clean: str) -> dict[str, Any] | None:
    passed_tests: list[str] = []
    failed_tests: list[str] = []
    verbose_re = re.compile(
        r"^(\S+::.+?)\s+(PASSED|FAILED|ERROR)(?:\s+\[\s*\d+%\s*\])?(?:\s+\([^)]*\))?\s*$"
    )
    short_re = re.compile(r"^(PASSED|FAILED|ERROR)\s+(\S+::.+?)(?:\s+-\s+.*|\s*)$")
    for raw_ln in clean.splitlines():
        stripped = raw_ln.strip()
        mv = verbose_re.match(stripped)
        if mv:
            node = _strip_trailing_duration(mv.group(1))
            if mv.group(2) == "PASSED":
                passed_tests.append(node)
            else:
                failed_tests.append(node)
            continue
        ms = short_re.match(stripped)
        if ms:
            node = _strip_trailing_duration(ms.group(2))
            if ms.group(1) == "PASSED":
                passed_tests.append(node)
            else:
                failed_tests.append(node)

    if not passed_tests and not failed_tests and re.search(
        r"^\s*Ran\s+\d+\s+tests?\s+in\s+", clean, re.MULTILINE
    ):
        return None

    # Scan from the bottom for pytest's final summary line containing passed/failed/error(s)
    pytest_summary_re = re.compile(
        r"^(?:=+\s*)?\d+\s+(?:passed|failed|errors?|skipped|xfailed|xpassed|warnings?)"
        r"(?:\s*,\s*\d+\s+[A-Za-z]+)*\s+in\s+\d+(?:\.\d+)?s\b"
    )
    summary_line: str | None = None
    for raw_ln in reversed(clean.splitlines()):
        stripped = raw_ln.strip()
        if not stripped:
            continue
        if (
            stripped.startswith("=")
            and re.search(r"\b\d+\s+(?:passed|failed|errors?)\b", stripped)
        ) or pytest_summary_re.match(stripped):
            summary_line = stripped
            break
    if summary_line is None and not passed_tests and not failed_tests:
        return None

    if summary_line is not None:
        p_m = re.search(r"(\d+)\s+passed", summary_line)
        f_m = re.search(r"(\d+)\s+failed", summary_line)
        e_m = re.search(r"(\d+)\s+errors?\b", summary_line)
        total_passed = int(p_m.group(1)) if p_m else 0
        total_failed = (int(f_m.group(1)) if f_m else 0) + (int(e_m.group(1)) if e_m else 0)
    else:
        total_passed = len(set(passed_tests))
        total_failed = len(set(failed_tests))

    return {
        "framework": "pytest",
        "tests_passed": total_passed,
        "tests_failed": total_failed,
        "passed_tests": passed_tests,
        "failed_tests": failed_tests,
    }


def _try_parse_unittest(clean: str) -> dict[str, Any] | None:
    u_match = re.search(r"Ran\s+(\d+)\s+tests?", clean)
    if not u_match:
        return None
    total = int(u_match.group(1))
    fail_m = re.search(r"failures=(\d+)", clean)
    err_m = re.search(r"errors=(\d+)", clean)
    total_failed = (int(fail_m.group(1)) if fail_m else 0) + (
        int(err_m.group(1)) if err_m else 0
    )
    total_passed = max(0, total - total_failed)

    passed_tests: list[str] = []
    failed_tests: list[str] = []
    u_line_re = re.compile(r"^(\S+)\s+\(([^)]+)\)\s+\.\.\.\s+(ok|FAIL|ERROR)\s*$")
    for raw_ln in clean.splitlines():
        m = u_line_re.match(raw_ln.strip())
        if not m:
            continue
        t_name, qual, status = m.group(1), m.group(2).strip(), m.group(3)
        node_id = qual if qual.endswith(f".{t_name}") or qual == t_name else f"{qual}::{t_name}"
        if status == "ok":
            passed_tests.append(node_id)
        else:
            failed_tests.append(node_id)

    return {
        "framework": "unittest",
        "tests_passed": total_passed,
        "tests_failed": total_failed,
        "passed_tests": passed_tests,
        "failed_tests": failed_tests,
    }


def parse_test_runner_details(output: str, exit_code: int) -> dict[str, Any]:
    """Layer 1: Parse polyglot test outputs into framework, counts, and canonical per-test node IDs."""
    clean = _ANSI_ESCAPE_RE.sub("", output or "")
    for parser in (
        _try_parse_junit_xml,
        _try_parse_go_test,
        _try_parse_cargo_test,
        _try_parse_vitest_or_jest,
        _try_parse_pytest,
        _try_parse_unittest,
    ):
        parsed = parser(clean)
        if parsed is not None:
            return _apply_nonzero_exit_floor(parsed, exit_code)

    generic = {
        "framework": "generic",
        "tests_passed": 1 if exit_code == 0 else 0,
        "tests_failed": 0 if exit_code == 0 else 1,
        "passed_tests": [],
        "failed_tests": [],
    }
    return _apply_nonzero_exit_floor(generic, exit_code)


def parse_test_runner_output(output: str, exit_code: int) -> tuple[int, int]:
    """Layer 1: Parse polyglot test runner output into (tests_passed, tests_failed)."""
    details = parse_test_runner_details(output, exit_code=exit_code)
    return int(details["tests_passed"]), int(details["tests_failed"])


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
