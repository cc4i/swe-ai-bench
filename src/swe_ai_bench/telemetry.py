"""4-layer telemetry collection, prompt-cache accounting, polyglot test parsing, and cost/hygiene scoring."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import shlex
from typing import Any
import xml.etree.ElementTree as ET

from swe_ai_bench.adapters import _resolve_transcript_file, resolve_brain_dirs
from swe_ai_bench.models import normalize_canonical_model


def _is_anthropic_model(model_key: str) -> bool:
    """Return True when the model name or its canonical form belongs to Anthropic Claude."""
    key_l = model_key.strip().lower()
    canon_l = normalize_canonical_model(model_key)
    return any(
        pref in key_l or pref in canon_l
        for pref in ("claude", "opus", "sonnet", "haiku")
    )


# Explicit 4-rate pricing per 1 Million tokens:
# (input_usd_per_1m, output_usd_per_1m, cache_read_usd_per_1m, cache_write_5m_usd_per_1m)
MODEL_FULL_PRICING_PER_1M: dict[str, tuple[float, float, float, float]] = {
    "claude-opus-5-5": (4.00, 20.00, 0.20, 5.00),
    "claude-opus-5.5": (4.00, 20.00, 0.20, 5.00),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10, 2.50),
    "claude-sonnet-5.5": (2.00, 10.00, 0.10, 2.50),
    "claude-haiku-5-5": (0.10, 0.50, 0.005, 0.125),
    "claude-haiku-5.5": (0.10, 0.50, 0.005, 0.125),
    "claude-opus-4-6": (5.00, 25.00, 0.50, 6.25),
    "claude-sonnet-4-6": (3.00, 15.00, 0.30, 3.75),
    "claude-opus": (4.00, 20.00, 0.20, 5.00),
    "claude-sonnet": (2.00, 10.00, 0.10, 2.50),
    "claude-haiku": (0.10, 0.50, 0.005, 0.125),
    "opus-5-5": (4.00, 20.00, 0.20, 5.00),
    "opus-5.5": (4.00, 20.00, 0.20, 5.00),
    "sonnet-5-5": (2.00, 10.00, 0.10, 2.50),
    "sonnet-5.5": (2.00, 10.00, 0.10, 2.50),
    "haiku-5-5": (0.10, 0.50, 0.005, 0.125),
    "haiku-5.5": (0.10, 0.50, 0.005, 0.125),
    "gemini-4-carbon": (4.00, 20.00, 0.20, 4.00),
    "gemini-4-neon": (3.00, 15.00, 0.15, 3.00),
    "gemini-4-hydrogen": (1.50, 7.50, 0.075, 1.50),
    "gemini-3.8-flash": (0.75, 3.75, 0.075, 0.75),
    "gemini-3.5-flash-lite": (0.30, 2.50, 0.03, 0.30),
    "gemini-3.1-pro": (2.00, 12.00, 0.20, 2.00),
    "gemini-pro": (2.00, 12.00, 0.20, 2.00),
    "gemini-flash": (0.75, 3.75, 0.075, 0.75),
    "gpt-5.4": (2.50, 15.00, 0.25, 2.50),
    "gpt-5.3-codex": (1.75, 14.00, 0.175, 1.75),
    "gpt-5.2-pro": (21.00, 168.00, 21.00, 21.00),
    "gpt-5.2-codex": (1.75, 14.00, 0.175, 1.75),
    "gpt-5.2": (1.75, 14.00, 0.175, 1.75),
    "gpt-5": (1.25, 10.00, 0.125, 1.25),
    "gpt-4.1": (2.00, 8.00, 0.50, 2.00),
    "default": (2.50, 10.00, 0.25, 2.50),
}

# Explicit 1-hour cache-write USD per 1M tokens (Anthropic 2.0x input; non-Anthropic matches cache_write)
MODEL_CACHE_WRITE_1H_PRICING_PER_1M: dict[str, float] = {
    k: (round(v[0] * 2.0, 6) if _is_anthropic_model(k) else v[3])
    for k, v in MODEL_FULL_PRICING_PER_1M.items()
}

# Derived backward-compatible 2-tuple pricing per 1 Million tokens: (input_usd_per_1m, output_usd_per_1m)
MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    k: (v[0], v[1]) for k, v in MODEL_FULL_PRICING_PER_1M.items()
}

_FILE_ARG_KEYS = (
    "Path",
    "AbsolutePath",
    "TargetFile",
    "SearchPath",
    "DirectoryPath",
    "file",
    "path",
    "file_path",
    "notebook_path",
    "target",
)

_INCLUSIVE_THINKING_TOOLS = frozenset({"antigravity", "agy", "codex", "codex-cli"})
_CODEX_TOOLS = frozenset({"codex", "codex-cli"})
_CLAUDE_TOOLS = frozenset({"claude", "claude-code"})
_AGY_TOOLS = frozenset({"antigravity", "agy"})

_AGY_READ_TOOLS = frozenset(
    {
        "view_file",
        "view_file_outline",
        "view_code_item",
        "read_file",
        "grep_search",
        "find_by_name",
        "list_dir",
    }
)
_AGY_EDIT_TOOLS = frozenset(
    {
        "replace_file_content",
        "multi_replace_file_content",
        "write_to_file",
        "edit_file",
        "write_file",
    }
)
_AGY_BASH_TOOLS = frozenset({"run_command", "command_status", "send_command_input"})

_CLAUDE_READ_TOOLS = frozenset({"read", "view", "glob", "grep", "ls"})
_CLAUDE_EDIT_TOOLS = frozenset({"edit", "write", "multiedit", "notebookedit"})
_CLAUDE_BASH_TOOLS = frozenset({"bash"})

_CODEX_EDIT_TOOLS = frozenset({"file_change", "apply_patch"})
_CODEX_BASH_TOOLS = frozenset({"command_execution", "local_shell_call"})
_CODEX_OTHER_TOOLS = frozenset({"mcp_tool_call", "web_search"})
_CODEX_ACTION_ITEM_TYPES = frozenset(
    {"agent_message", "command_execution", "file_change", "mcp_tool_call", "web_search"}
)
_SHELL_OPERATORS = frozenset({"|", "&&", "||", ";", ">", ">>", "<", "2>&1", "&"})
_PATTERN_META_CHARS = frozenset("*?[]()|+^$\\")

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
    if _is_anthropic_model(key_l):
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

    matched_builtin = _match_catalog_key(model, list(MODEL_FULL_PRICING_PER_1M.keys()))
    key_used = matched_builtin if matched_builtin is not None else "default"
    in_rate, out_rate, cr_rate, cw_rate = MODEL_FULL_PRICING_PER_1M[key_used]
    return (in_rate, out_rate, cr_rate, cw_rate, "pricing_table")


def resolve_model_cache_write_1h_rate(
    model: str,
    pricing_override: dict[str, float] | None = None,
    custom_pricing_catalog: dict[str, dict[str, float]] | None = None,
) -> float:
    """Resolve 1-hour cache-write USD per 1M tokens for built-in or custom pricing."""
    if pricing_override is not None:
        if "cache_write_1h" in pricing_override:
            return float(pricing_override["cache_write_1h"])
        in_r, _out_r, _cr_r, cw_r = _expand_pricing_dict(model, pricing_override)
        return round(in_r * 2.0, 6) if _is_anthropic_model(model) else cw_r

    if custom_pricing_catalog:
        matched_custom = _match_catalog_key(model, list(custom_pricing_catalog.keys()))
        if matched_custom is not None:
            entry = custom_pricing_catalog[matched_custom]
            if "cache_write_1h" in entry:
                return float(entry["cache_write_1h"])
            in_r, _out_r, _cr_r, cw_r = _expand_pricing_dict(matched_custom, entry)
            if _is_anthropic_model(matched_custom) or _is_anthropic_model(model):
                return round(in_r * 2.0, 6)
            return cw_r

    matched_builtin = _match_catalog_key(model, list(MODEL_FULL_PRICING_PER_1M.keys()))
    key_used = matched_builtin if matched_builtin is not None else "default"
    return MODEL_CACHE_WRITE_1H_PRICING_PER_1M[key_used]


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
    cache_creation_1h_tokens: int = 0,
    uncached_input_tokens: int | None = None,
    pricing_override: dict[str, float] | None = None,
    custom_pricing_catalog: dict[str, dict[str, float]] | None = None,
) -> float:
    """Layer 3: Estimate cache-aware USD cost (including 5m/1h cache-write split) from model and token counts."""
    in_rate, out_rate, cr_rate, cw_rate, _src = resolve_model_pricing(
        model,
        pricing_override=pricing_override,
        custom_pricing_catalog=custom_pricing_catalog,
    )
    c_read = max(0, cache_read_tokens)
    c_create = max(0, cache_creation_tokens)
    c1h = min(c_create, max(0, cache_creation_1h_tokens))
    c5m = max(0, c_create - c1h)
    cw_1h_rate = (
        resolve_model_cache_write_1h_rate(
            model,
            pricing_override=pricing_override,
            custom_pricing_catalog=custom_pricing_catalog,
        )
        if c1h > 0
        else cw_rate
    )
    if uncached_input_tokens is None:
        uncached = max(0, max(0, prompt_tokens) - c_read - c_create)
    else:
        uncached = max(0, uncached_input_tokens)
    comp = max(0, completion_tokens)
    cost = (
        (uncached / 1_000_000.0) * in_rate
        + (c_read / 1_000_000.0) * cr_rate
        + (c5m / 1_000_000.0) * cw_rate
        + (c1h / 1_000_000.0) * cw_1h_rate
        + (comp / 1_000_000.0) * out_rate
    )
    return round(cost, 6)


def reprice_telemetry_totals(
    *,
    model: str,
    uncached_input_tokens: int,
    cache_read_tokens: int,
    cache_creation_tokens: int,
    cache_creation_1h_tokens: int = 0,
    completion_tokens: int = 0,
    telemetry_source: str = "native",
    provider_cost_usd: float | None = None,
    estimated_cache_write_tokens: int = 0,
    cache_write_unmeasured: bool | None = None,
    pricing_override: dict[str, float] | None = None,
    custom_pricing_catalog: dict[str, dict[str, float]] | None = None,
    estimate_unmeasured_cache_writes: bool = False,
    cache_write_ttl: str = "5m",
    custom_submodel_cost_usd: float | None = None,
) -> dict[str, Any]:
    """Compute grounded cost, unmeasured cache-write provenance, and opt-in sensitivity bounds."""
    del cache_write_unmeasured  # Derived strictly from current pricing & telemetry provenance
    uncached = max(0, int(uncached_input_tokens))
    c_read = max(0, int(cache_read_tokens))
    c_create = max(0, int(cache_creation_tokens))
    c1h = min(c_create, max(0, int(cache_creation_1h_tokens)))
    comp = max(0, int(completion_tokens))
    prompt_total = uncached + c_read + c_create
    ttl = cache_write_ttl.strip().lower() if cache_write_ttl else "5m"

    in_r, _out_r, _cr_r, cw_r, resolved_rate_source = resolve_model_pricing(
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
            prompt_tokens=prompt_total,
            completion_tokens=comp,
            cache_read_tokens=c_read,
            cache_creation_tokens=c_create,
            cache_creation_1h_tokens=c1h,
            uncached_input_tokens=uncached,
            pricing_override=pricing_override,
            custom_pricing_catalog=custom_pricing_catalog,
        )
        cost_source = "estimated"
    elif resolved_rate_source == "custom_pricing":
        if custom_submodel_cost_usd is not None:
            cost = round(custom_submodel_cost_usd, 6)
        else:
            cost = estimate_cost_usd(
                model=model,
                prompt_tokens=prompt_total,
                completion_tokens=comp,
                cache_read_tokens=c_read,
                cache_creation_tokens=c_create,
                cache_creation_1h_tokens=c1h,
                uncached_input_tokens=uncached,
                pricing_override=pricing_override,
                custom_pricing_catalog=custom_pricing_catalog,
            )
        cost_source = "custom_pricing"
    elif provider_cost_usd is not None:
        cost = round(provider_cost_usd, 6)
        cost_source = "provider"
    else:
        if custom_submodel_cost_usd is not None:
            cost = round(custom_submodel_cost_usd, 6)
        else:
            cost = estimate_cost_usd(
                model=model,
                prompt_tokens=prompt_total,
                completion_tokens=comp,
                cache_read_tokens=c_read,
                cache_creation_tokens=c_create,
                cache_creation_1h_tokens=c1h,
                uncached_input_tokens=uncached,
            )
        cost_source = "pricing_table"

    unmeasured_eligible = (
        is_telemetry_measured(telemetry_source)
        and _is_anthropic_model(model)
        and c_read > 0
        and c_create == 0
        and cost_source != "provider"
        and cw_r > in_r
    )
    est_cw_bound = max(0, int(estimated_cache_write_tokens)) if unmeasured_eligible else 0
    cw_unmeasured = unmeasured_eligible

    if estimate_unmeasured_cache_writes and cw_unmeasured and est_cw_bound > 0:
        shift = min(uncached, est_cw_bound)
        if shift > 0:
            uncached -= shift
            c_create += shift
            if ttl == "1h":
                c1h += shift
            cw_unmeasured = False
            prompt_total = uncached + c_read + c_create
            cost = estimate_cost_usd(
                model=model,
                prompt_tokens=prompt_total,
                completion_tokens=comp,
                cache_read_tokens=c_read,
                cache_creation_tokens=c_create,
                cache_creation_1h_tokens=c1h,
                uncached_input_tokens=uncached,
                pricing_override=pricing_override,
                custom_pricing_catalog=custom_pricing_catalog,
            )
            if "+cache_write_est" not in cost_source:
                cost_source = f"{cost_source}+cache_write_est"

    return {
        "prompt_tokens": prompt_total,
        "uncached_input_tokens": uncached,
        "cache_read_tokens": c_read,
        "cache_creation_tokens": c_create,
        "cache_creation_1h_tokens": c1h,
        "estimated_cost_usd": cost,
        "cost_source": cost_source,
        "cache_write_unmeasured": cw_unmeasured,
        "estimated_cache_write_tokens": est_cw_bound,
    }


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


def _extract_usage_core(
    src: dict[str, Any], *, tool: str = ""
) -> tuple[int, int, int, int, int, int, int, bool]:
    """Extract (raw_in, uncached_in, cache_read, cache_create, cache_create_1h, completion, thinking, has_usage)."""
    raw_in = _safe_nonneg_int(
        src.get("input_tokens") or src.get("prompt_tokens") or src.get("inputTokens")
    )
    base_out = _safe_nonneg_int(
        src.get("output_tokens") or src.get("completion_tokens") or src.get("outputTokens")
    )
    explicit_think = _safe_nonneg_int(src.get("thinking_tokens"))

    reasoning_sub = _safe_nonneg_int(src.get("reasoning_output_tokens"))
    for dkey in ("output_tokens_details", "completion_tokens_details"):
        dobj = src.get(dkey)
        if isinstance(dobj, dict):
            reasoning_sub = max(reasoning_sub, _safe_nonneg_int(dobj.get("reasoning_tokens")))

    disjoint_read = _safe_nonneg_int(
        src.get("cache_read_tokens")
        or src.get("cache_read_input_tokens")
        or src.get("cacheReadInputTokens")
    )
    cc_obj = src.get("cache_creation")
    disjoint_create_1h = 0
    disjoint_create_5m = 0
    if isinstance(cc_obj, dict):
        disjoint_create_1h = _safe_nonneg_int(cc_obj.get("ephemeral_1h_input_tokens"))
        disjoint_create_5m = _safe_nonneg_int(cc_obj.get("ephemeral_5m_input_tokens"))
    disjoint_create_top = _safe_nonneg_int(
        src.get("cache_creation_tokens")
        or src.get("cache_creation_input_tokens")
        or src.get("cacheCreationInputTokens")
        or src.get("cache_write_input_tokens")
    )
    disjoint_create = max(disjoint_create_top, disjoint_create_1h + disjoint_create_5m)
    disjoint_create_1h = min(disjoint_create, disjoint_create_1h)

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

    has_usage = (
        raw_in
        + base_out
        + explicit_think
        + reasoning_sub
        + disjoint_read
        + disjoint_create
        + subset_read
    ) > 0
    if not has_usage:
        return (0, 0, 0, 0, 0, 0, 0, False)

    # Thinking / reasoning token disambiguation (3-tier priority)
    tool_norm = tool.lower().strip()
    total_tok = _safe_nonneg_int(src.get("total_tokens"))
    decided_thinking = False
    completion_tokens = base_out
    thinking_tokens = 0

    if total_tok > 0 and explicit_think > 0 and base_out >= explicit_think:
        cache_disjoint_sum = disjoint_read + disjoint_create
        if total_tok == raw_in + base_out or (
            cache_disjoint_sum > 0 and total_tok == raw_in + cache_disjoint_sum + base_out
        ):
            completion_tokens = base_out
            thinking_tokens = explicit_think
            decided_thinking = True
        elif total_tok == raw_in + base_out + explicit_think or total_tok == (
            raw_in + cache_disjoint_sum + base_out + explicit_think
        ):
            completion_tokens = base_out + explicit_think
            thinking_tokens = explicit_think
            decided_thinking = True

    if not decided_thinking and explicit_think == 0 and reasoning_sub > 0:
        completion_tokens = base_out
        thinking_tokens = min(base_out, reasoning_sub)
        decided_thinking = True

    if not decided_thinking and explicit_think > 0:
        if tool_norm in _INCLUSIVE_THINKING_TOOLS and base_out >= explicit_think:
            completion_tokens = base_out
        else:
            completion_tokens = base_out + explicit_think
        thinking_tokens = explicit_think

    # Independent cache_read vs cache_write normalization
    if disjoint_read > 0:
        c_read = disjoint_read
    elif subset_read > 0:
        c_read = min(raw_in, subset_read) if raw_in > 0 else subset_read
    else:
        c_read = 0

    if subset_read > 0 and disjoint_read == 0:
        uncached = max(0, raw_in - c_read - disjoint_create)
    elif disjoint_create > 0 and disjoint_read == 0 and tool_norm in _CODEX_TOOLS:
        uncached = max(0, raw_in - c_read - disjoint_create)
    else:
        uncached = raw_in

    return (
        raw_in,
        uncached,
        c_read,
        disjoint_create,
        disjoint_create_1h,
        completion_tokens,
        thinking_tokens,
        True,
    )


def _extract_usage_from_mapping(
    src: dict[str, Any], *, tool: str = ""
) -> tuple[int, int, int, int, int, int, bool]:
    """Extract normalized (uncached_in, cache_read, cache_create, cache_create_1h, completion_tokens, thinking_tokens, has_usage)."""
    _raw_in, uncached, c_read, c_create, c_1h, comp, think, has_u = _extract_usage_core(
        src, tool=tool
    )
    return (uncached, c_read, c_create, c_1h, comp, think, has_u)


def _classify_tool_call(tool_name: str, *, adapter_tool: str = "") -> str:
    name_l = tool_name.strip().lower()
    if not name_l:
        return "other"
    tool_l = adapter_tool.strip().lower()
    if tool_l in _AGY_TOOLS:
        if name_l in _AGY_READ_TOOLS:
            return "read"
        if name_l in _AGY_EDIT_TOOLS:
            return "edit"
        if name_l in _AGY_BASH_TOOLS:
            return "bash"
        return "other"
    if tool_l in _CLAUDE_TOOLS:
        if name_l in _CLAUDE_READ_TOOLS:
            return "read"
        if name_l in _CLAUDE_EDIT_TOOLS:
            return "edit"
        if name_l in _CLAUDE_BASH_TOOLS:
            return "bash"
        return "other"
    if tool_l in _CODEX_TOOLS:
        if name_l in _CODEX_EDIT_TOOLS:
            return "edit"
        if name_l in _CODEX_BASH_TOOLS:
            return "bash"
        return "other"
    # Generic / unspecified adapter fallback across canonical sets
    if name_l in _AGY_READ_TOOLS or name_l in _CLAUDE_READ_TOOLS:
        return "read"
    if name_l in _AGY_EDIT_TOOLS or name_l in _CLAUDE_EDIT_TOOLS or name_l in _CODEX_EDIT_TOOLS:
        return "edit"
    if name_l in _AGY_BASH_TOOLS or name_l in _CLAUDE_BASH_TOOLS or name_l in _CODEX_BASH_TOOLS:
        return "bash"
    return "other"


def _record_tool_call(counts: dict[str, int], tool_name: Any, *, adapter_tool: str = "") -> None:
    if not isinstance(tool_name, str) or not tool_name.strip():
        return
    bucket = _classify_tool_call(tool_name, adapter_tool=adapter_tool)
    counts[bucket] = counts.get(bucket, 0) + 1


def _extract_paths_from_mapping(
    args: dict[str, Any],
    inspected_set: set[str],
    worktree_prefixes: list[str],
) -> None:
    for fk in _FILE_ARG_KEYS:
        fv = args.get(fk)
        if isinstance(fv, str):
            norm_fv = _normalize_inspected_path(fv, worktree_prefixes)
            if norm_fv:
                inspected_set.add(norm_fv)
    pat = args.get("pattern")
    if isinstance(pat, str):
        pat_clean = pat.strip().strip('"').strip()
        if (
            pat_clean
            and not any(ch in _PATTERN_META_CHARS for ch in pat_clean)
            and ("/" in pat_clean or bool(Path(pat_clean).suffix))
        ):
            norm_pat = _normalize_inspected_path(pat_clean, worktree_prefixes)
            if norm_pat:
                inspected_set.add(norm_pat)


def _tokenize_command_words(command: str, depth: int = 0) -> list[str]:
    try:
        raw_tokens = shlex.split(command)
    except ValueError:
        raw_tokens = command.split()
    tokens: list[str] = []
    idx = 0
    while idx < len(raw_tokens):
        tok = raw_tokens[idx]
        if depth == 0 and tok in ("-c", "-lc") and idx + 1 < len(raw_tokens):
            tokens.extend(_tokenize_command_words(raw_tokens[idx + 1], depth=1))
            idx += 2
            continue
        tokens.append(tok)
        idx += 1
    return tokens


def _extract_codex_command_paths(
    command: str,
    inspected_set: set[str],
    worktree_path: str | Path | None,
    worktree_prefixes: list[str],
) -> None:
    if not command.strip():
        return
    wt_dir = Path(worktree_path) if worktree_path is not None else None
    wt_exists = bool(wt_dir is not None and wt_dir.is_dir())
    for raw_tok in _tokenize_command_words(command):
        tok = raw_tok.strip().strip("'\"").rstrip(",;:")
        if not tok or tok.startswith("-") or tok.startswith("$") or tok in _SHELL_OPERATORS:
            continue
        if "://" in tok or "=" in tok:
            continue
        if "::" in tok:
            tok = tok.split("::", 1)[0]
        if ".." in Path(tok).parts:
            continue
        rel = _normalize_inspected_path(tok, worktree_prefixes)
        if not rel or rel.startswith("/") or ".." in rel.split("/"):
            continue
        if wt_exists and wt_dir is not None:
            try:
                candidate = (wt_dir / rel).resolve()
                wt_resolved = wt_dir.resolve()
                candidate.relative_to(wt_resolved)
                if candidate.is_file():
                    inspected_set.add(rel)
            except (OSError, ValueError):
                continue
        else:
            p_rel = Path(rel)
            has_slash_file = "/" in rel and not rel.endswith("/")
            has_alpha_ext = (
                bool(p_rel.suffix)
                and any(c.isalpha() for c in p_rel.stem)
                and any(c.isalpha() for c in p_rel.suffix)
            )
            if has_slash_file or has_alpha_ext:
                inspected_set.add(rel)


def _is_contained_regular_file(path: Path, base_dir: Path) -> bool:
    try:
        if path.is_symlink() or not path.is_file():
            return False
        path.resolve().relative_to(base_dir.resolve())
        return True
    except (OSError, ValueError):
        return False


def _find_claude_session_transcript(session_id: Any) -> Path | None:
    if not _is_safe_conversation_id(session_id):
        return None
    sid = str(session_id).strip()
    env_cfg = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    base = Path(env_cfg).expanduser() / "projects" if env_cfg else Path.home() / ".claude" / "projects"
    if not base.is_dir():
        return None
    target_name = f"{sid}.jsonl"
    try:
        candidates = [p for p in base.rglob(target_name) if _is_contained_regular_file(p, base)]
    except OSError:
        return None
    if not candidates:
        return None
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0]


def _find_codex_rollout_transcript(thread_id: Any) -> Path | None:
    if not _is_safe_conversation_id(thread_id):
        return None
    tid = str(thread_id).strip()
    env_home = os.environ.get("CODEX_HOME", "").strip()
    base = Path(env_home).expanduser() / "sessions" if env_home else Path.home() / ".codex" / "sessions"
    if not base.is_dir():
        return None
    try:
        candidates = [
            p
            for p in base.rglob(f"rollout-*{tid}.jsonl")
            if _is_contained_regular_file(p, base)
        ]
    except OSError:
        return None
    if not candidates:
        return None
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0]


def _merge_claude_assistant_message(
    store: dict[tuple[str, str], dict[str, Any]],
    msg: dict[str, Any],
    seq_idx: int,
) -> None:
    msg_id = msg.get("id")
    key = ("id", msg_id.strip()) if isinstance(msg_id, str) and msg_id.strip() else ("idx", str(seq_idx))
    existing = store.get(key)
    content_blocks = msg.get("content") if isinstance(msg.get("content"), list) else []
    tool_uses: list[dict[str, Any]] = []
    seen_tu_ids: set[str] = set()
    split_tool_frames = bool(existing.get("split_tool_frames")) if existing is not None else False
    if existing is not None:
        for prev_tu in existing.get("tool_uses", []):
            tu_id = prev_tu.get("id")
            if isinstance(tu_id, str) and tu_id:
                seen_tu_ids.add(tu_id)
                tool_uses.append(prev_tu)
    had_prev_ids = bool(seen_tu_ids)
    has_id_blocks = any(isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id") for b in content_blocks)
    if has_id_blocks:
        for b in content_blocks:
            if isinstance(b, dict) and b.get("type") == "tool_use":
                tu_id = b.get("id")
                if isinstance(tu_id, str) and tu_id:
                    if tu_id in seen_tu_ids:
                        tool_uses = [b if x.get("id") == tu_id else x for x in tool_uses]
                    else:
                        if had_prev_ids:
                            split_tool_frames = True
                        seen_tu_ids.add(tu_id)
                        tool_uses.append(b)
                else:
                    tool_uses.append(b)
    else:
        new_tus = [b for b in content_blocks if isinstance(b, dict) and b.get("type") == "tool_use"]
        if new_tus:
            tool_uses = new_tus
        elif existing is not None:
            tool_uses = list(existing.get("tool_uses", []))

    usage_dict = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
    store[key] = {"usage": usage_dict, "tool_uses": tool_uses, "split_tool_frames": split_tool_frames}


def _collect_claude_assistant_totals(
    store: dict[tuple[str, str], dict[str, Any]],
    *,
    tool: str,
    adapter_tool: str,
    inspected_set: set[str],
    worktree_prefixes: list[str],
    tool_calls: dict[str, int],
    turn_records: list[tuple[int, int]],
) -> tuple[int, int, int, int, int, int, bool]:
    u_in_sum = 0
    cr_sum = 0
    cw_sum = 0
    c1h_sum = 0
    out_sum = 0
    think_sum = 0
    has_any = False

    for entry in store.values():
        for tu in entry.get("tool_uses", []):
            tu_name = tu.get("name")
            _record_tool_call(tool_calls, tu_name, adapter_tool=adapter_tool)
            tu_input = tu.get("input")
            if isinstance(tu_input, dict):
                _extract_paths_from_mapping(tu_input, inspected_set, worktree_prefixes)

        usage = entry.get("usage")
        if isinstance(usage, dict) and usage:
            u_in, u_cr, u_cw, u_c1h, u_out, u_think, has_u = _extract_usage_from_mapping(
                usage, tool=tool
            )
            if has_u:
                u_in_sum += u_in
                cr_sum += u_cr
                cw_sum += u_cw
                c1h_sum += u_c1h
                out_sum += u_out
                think_sum += u_think
                has_any = True
                turn_records.append((u_in + u_cr + u_cw, u_cr))

    return (u_in_sum, cr_sum, cw_sum, c1h_sum, out_sum, think_sum, has_any)


def _sum_claude_model_usage(
    model_usage: dict[str, Any],
    *,
    primary_model: str,
    result_c1h: int,
    tool: str,
    pricing_override: dict[str, float] | None,
    custom_pricing_catalog: dict[str, dict[str, float]] | None,
) -> tuple[int, int, int, int, int, int, float | None, float, bool, bool]:
    entries: list[tuple[str, int, int, int, int, int, int, float | None, bool]] = []
    for sub_model, sub_raw in model_usage.items():
        if not isinstance(sub_raw, dict):
            continue
        u_in, u_cr, u_cw, u_c1h, u_out, u_think, has_u = _extract_usage_from_mapping(
            sub_raw, tool=tool
        )
        sub_cost = _safe_nonneg_float(sub_raw.get("costUSD"))
        sub_basis = str(sub_raw.get("costBasis") or "").strip().lower()
        sub_reliable = sub_cost is not None and sub_basis != "unknown" and _is_anthropic_model(str(sub_model))
        if has_u or sub_cost is not None:
            entries.append((str(sub_model), u_in, u_cr, u_cw, u_c1h, u_out, u_think, sub_cost, sub_reliable))

    if not entries:
        return (0, 0, 0, 0, 0, 0, None, 0.0, False, True)

    # Route result.usage.cache_creation.ephemeral_1h_input_tokens onto matching primary entries
    c1h_allocs = [e[4] for e in entries]
    if result_c1h > 0 and sum(c1h_allocs) == 0:
        if len(entries) == 1:
            c1h_allocs[0] = min(entries[0][3], result_c1h)
        else:
            prim_canon = normalize_canonical_model(primary_model)
            prim_l = primary_model.strip().lower()
            matching_idxs = [
                idx
                for idx, e in enumerate(entries)
                if e[3] > 0
                and (
                    normalize_canonical_model(e[0]) == prim_canon
                    or prim_canon in normalize_canonical_model(e[0])
                    or normalize_canonical_model(e[0]) in prim_canon
                    or e[0].strip().lower() == prim_l
                )
            ]
            target_idxs = matching_idxs or [idx for idx, e in enumerate(entries) if e[3] > 0]
            total_cw_target = sum(entries[idx][3] for idx in target_idxs)
            if total_cw_target > 0:
                remaining = min(total_cw_target, result_c1h)
                for pos, idx in enumerate(target_idxs):
                    cap = entries[idx][3]
                    if pos == len(target_idxs) - 1:
                        alloc = min(cap, remaining)
                    else:
                        alloc = min(cap, remaining, round(result_c1h * cap / total_cw_target))
                    c1h_allocs[idx] = alloc
                    remaining -= alloc

    tot_in = sum(e[1] for e in entries)
    tot_cr = sum(e[2] for e in entries)
    tot_cw = sum(e[3] for e in entries)
    tot_c1h = sum(c1h_allocs)
    tot_out = sum(e[5] for e in entries)
    tot_think = sum(e[6] for e in entries)

    provider_cost_reliable = all(e[8] for e in entries)
    provider_costs = [e[7] for e in entries]
    provider_cost_sum = (
        sum(c for c in provider_costs if c is not None)
        if provider_cost_reliable and all(c is not None for c in provider_costs)
        else None
    )
    computed_submodel_cost = sum(
        estimate_cost_usd(
            model=e[0],
            prompt_tokens=e[1] + e[2] + e[3],
            completion_tokens=e[5],
            cache_read_tokens=e[2],
            cache_creation_tokens=e[3],
            cache_creation_1h_tokens=c1h_allocs[idx],
            uncached_input_tokens=e[1],
            pricing_override=pricing_override,
            custom_pricing_catalog=custom_pricing_catalog,
        )
        for idx, e in enumerate(entries)
    )
    return (
        tot_in,
        tot_cr,
        tot_cw,
        tot_c1h,
        tot_out,
        tot_think,
        provider_cost_sum,
        computed_submodel_cost,
        True,
        provider_cost_reliable,
    )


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
    tool: str = "",
    allow_host_transcript_lookup: bool = True,
    estimate_unmeasured_cache_writes: bool = False,
    cache_write_ttl: str = "5m",
) -> dict[str, Any]:
    """Hybrid telemetry parser extracting Layer 2 & Layer 3 metrics with v1.6.0 normalization."""
    combined = f"{stdout}\n{stderr}"
    worktree_prefixes = _build_worktree_prefixes(worktree_path)
    tool_norm = tool.strip().lower()

    s_uncached = 0
    s_cache_read = 0
    s_cache_create = 0
    s_cache_create_1h = 0
    s_out = 0
    s_think = 0
    s_has_usage = False
    s_tool_calls: dict[str, int] = {"read": 0, "edit": 0, "bash": 0, "other": 0}
    s_turn_records: list[tuple[int, int]] = []

    t_uncached = 0
    t_cache_read = 0
    t_cache_create = 0
    t_cache_create_1h = 0
    t_out = 0
    t_think = 0
    t_has_usage = False
    t_tool_calls: dict[str, int] = {"read": 0, "edit": 0, "bash": 0, "other": 0}
    t_turn_records: list[tuple[int, int]] = []

    provider_total_cost: float | None = None
    provider_step_cost_sum = 0.0
    has_step_cost = False
    custom_submodel_cost_usd: float | None = None

    total_turns = 0
    transcript_turns = 0
    codex_action_item_turns = 0
    rollout_api_turns = 0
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
    claude_session_ids: list[str] = []
    codex_thread_ids: list[str] = []
    claude_assistant_msgs: dict[tuple[str, str], dict[str, Any]] = {}
    claude_assistant_seq = 0
    claude_result_obj: dict[str, Any] | None = None
    codex_turn_snaps: list[tuple[int, int, int, int, int, int, int]] = []
    saw_codex_schema = False

    def _consume_json_obj(obj: dict[str, Any]) -> None:
        nonlocal s_uncached, s_cache_read, s_cache_create, s_cache_create_1h, s_out, s_think, s_has_usage
        nonlocal provider_total_cost, provider_step_cost_sum, has_step_cost
        nonlocal total_turns, codex_action_item_turns, patch_failures, errors_triggered, errors_resolved
        nonlocal claude_assistant_seq, claude_result_obj, saw_codex_schema

        obj_type = obj.get("type")
        if obj_type in ("turn", "tool_use", "PLANNER_RESPONSE", "turn.completed"):
            total_turns += 1

        if obj_type == "thread.started":
            saw_codex_schema = True
            tid = obj.get("thread_id")
            if isinstance(tid, str) and tid.strip():
                codex_thread_ids.append(tid.strip())

        sid = obj.get("session_id")
        if isinstance(sid, str) and sid.strip():
            claude_session_ids.append(sid.strip())

        # Claude stream-json assistant / user / result handling
        if obj_type == "assistant" and isinstance(obj.get("message"), dict):
            claude_assistant_seq += 1
            _merge_claude_assistant_message(claude_assistant_msgs, obj["message"], claude_assistant_seq)
            return

        if obj_type == "user" and isinstance(obj.get("message"), dict):
            u_content = obj["message"].get("content")
            if isinstance(u_content, list):
                for block in u_content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        if block.get("is_error") is True:
                            errors_triggered += 1
                        elif errors_triggered > errors_resolved:
                            errors_resolved += 1
            return

        if obj_type == "result":
            claude_result_obj = obj
            for turn_key in ("turns", "num_turns"):
                val = obj.get(turn_key)
                if isinstance(val, int) and not isinstance(val, bool):
                    total_turns = max(total_turns, val)
            tc_usd = _safe_nonneg_float(obj.get("total_cost_usd"))
            if tc_usd is not None:
                provider_total_cost = tc_usd
            return

        # Codex item.completed handling
        if obj_type == "item.completed" and isinstance(obj.get("item"), dict):
            saw_codex_schema = True
            item = obj["item"]
            item_type = str(item.get("type") or "").strip()
            if item_type in _CODEX_ACTION_ITEM_TYPES:
                codex_action_item_turns += 1
            if item_type in ("file_change", "command_execution", "mcp_tool_call", "web_search"):
                _record_tool_call(s_tool_calls, item_type, adapter_tool=tool or "codex")
            if item_type == "file_change":
                for ch in item.get("changes") or []:
                    if isinstance(ch, dict) and isinstance(ch.get("path"), str):
                        norm_p = _normalize_inspected_path(ch["path"], worktree_prefixes)
                        if norm_p:
                            inspected_set.add(norm_p)
            elif item_type == "mcp_tool_call":
                m_args = item.get("arguments")
                if isinstance(m_args, str):
                    try:
                        m_args = json.loads(m_args)
                    except json.JSONDecodeError:
                        m_args = {}
                if isinstance(m_args, dict):
                    _extract_paths_from_mapping(m_args, inspected_set, worktree_prefixes)
            elif item_type == "command_execution":
                cmd = item.get("command")
                if isinstance(cmd, str):
                    _extract_codex_command_paths(cmd, inspected_set, worktree_path, worktree_prefixes)
                exit_code = item.get("exit_code")
                if isinstance(exit_code, int) and exit_code != 0:
                    errors_triggered += 1
                elif exit_code == 0 and errors_triggered > errors_resolved:
                    errors_resolved += 1
            return

        # Codex turn.completed handling
        if obj_type == "turn.completed":
            usage_tc = obj.get("usage") if isinstance(obj.get("usage"), dict) else obj
            if isinstance(usage_tc, dict):
                if "cached_input_tokens" in usage_tc or "reasoning_output_tokens" in usage_tc:
                    saw_codex_schema = True
                raw_in, u_in, u_cr, u_cw, u_c1h, u_out, u_think, has_u = _extract_usage_core(
                    usage_tc, tool=tool or "codex"
                )
                if has_u:
                    codex_turn_snaps.append((raw_in, u_in, u_cr, u_cw, u_c1h, u_out, u_think))
            return

        # Generic / Antigravity JSON handling
        if obj_type in ("turn", "tool_use") and obj.get("tool"):
            _record_tool_call(s_tool_calls, obj.get("tool"), adapter_tool=tool)

        file_ref = (
            obj.get("Path")
            or obj.get("file")
            or obj.get("path")
            or obj.get("TargetFile")
            or obj.get("AbsolutePath")
            or obj.get("file_path")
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
            u_in, u_cr, u_cw, u_c1h, u_out, u_think, has_u = _extract_usage_from_mapping(
                usage, tool=tool
            )
            if has_u:
                s_uncached += u_in
                s_cache_read += u_cr
                s_cache_create += u_cw
                s_cache_create_1h += u_c1h
                s_out += u_out
                s_think += u_think
                s_has_usage = True
                if obj_type in ("turn", "PLANNER_RESPONSE"):
                    s_turn_records.append((u_in + u_cr + u_cw, u_cr))
        else:
            u_in, u_cr, u_cw, u_c1h, u_out, u_think, has_u = _extract_usage_from_mapping(
                obj, tool=tool
            )
            if has_u:
                s_uncached += u_in
                s_cache_read += u_cr
                s_cache_create += u_cw
                s_cache_create_1h += u_c1h
                s_out += u_out
                s_think += u_think
                s_has_usage = True
                if obj_type in ("turn", "PLANNER_RESPONSE"):
                    s_turn_records.append((u_in + u_cr + u_cw, u_cr))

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

        if allow_host_transcript_lookup:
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

    # Finalize Claude stream-json assistant + result precedence (zero double-counting)
    if claude_assistant_msgs:
        ca_in, ca_cr, ca_cw, ca_c1h, ca_out, ca_think, ca_has = _collect_claude_assistant_totals(
            claude_assistant_msgs,
            tool=tool,
            adapter_tool=tool or "claude-code",
            inspected_set=inspected_set,
            worktree_prefixes=worktree_prefixes,
            tool_calls=s_tool_calls,
            turn_records=s_turn_records,
        )
        if claude_result_obj is None:
            total_turns = max(total_turns, len(claude_assistant_msgs))
        if ca_has and claude_result_obj is None:
            s_uncached += ca_in
            s_cache_read += ca_cr
            s_cache_create += ca_cw
            s_cache_create_1h += ca_c1h
            s_out += ca_out
            s_think += ca_think
            s_has_usage = True

    if claude_result_obj is not None:
        res_usage = claude_result_obj.get("usage")
        res_u_tuple = (
            _extract_usage_from_mapping(res_usage, tool=tool)
            if isinstance(res_usage, dict)
            else (0, 0, 0, 0, 0, 0, False)
        )
        res_model_usage = claude_result_obj.get("modelUsage")
        if isinstance(res_model_usage, dict) and res_model_usage:
            (
                mu_in,
                mu_cr,
                mu_cw,
                mu_c1h,
                mu_out,
                mu_think,
                mu_provider_sum,
                mu_computed_cost,
                mu_has,
                mu_provider_reliable,
            ) = _sum_claude_model_usage(
                res_model_usage,
                primary_model=model,
                result_c1h=res_u_tuple[3],
                tool=tool,
                pricing_override=pricing_override,
                custom_pricing_catalog=custom_pricing_catalog,
            )
            if not mu_provider_reliable:
                # Claude Code sets costBasis="unknown" on LiteLLM non-Anthropic models and falls back to Opus rates.
                provider_total_cost = None
            if mu_has:
                s_uncached += mu_in
                s_cache_read += mu_cr
                s_cache_create += mu_cw
                s_cache_create_1h += mu_c1h
                s_out += mu_out
                s_think += mu_think
                s_has_usage = True
                if mu_provider_reliable and provider_total_cost is None and mu_provider_sum is not None:
                    provider_total_cost = mu_provider_sum
                custom_submodel_cost_usd = mu_computed_cost
        elif res_u_tuple[6]:
            if not _is_anthropic_model(model):
                provider_total_cost = None
            s_uncached += res_u_tuple[0]
            s_cache_read += res_u_tuple[1]
            s_cache_create += res_u_tuple[2]
            s_cache_create_1h += res_u_tuple[3]
            s_out += res_u_tuple[4]
            s_think += res_u_tuple[5]
            s_has_usage = True
        elif claude_assistant_msgs:
            if not _is_anthropic_model(model):
                provider_total_cost = None
            # Result lacked usage/modelUsage: fall back to deduplicated assistant stream
            ca_in, ca_cr, ca_cw, ca_c1h, ca_out, ca_think, ca_has = _collect_claude_assistant_totals(
                claude_assistant_msgs,
                tool=tool,
                adapter_tool=tool or "claude-code",
                inspected_set=set(),
                worktree_prefixes=worktree_prefixes,
                tool_calls={},
                turn_records=[],
            )
            if ca_has:
                s_uncached += ca_in
                s_cache_read += ca_cr
                s_cache_create += ca_cw
                s_cache_create_1h += ca_c1h
                s_out += ca_out
                s_think += ca_think
                s_has_usage = True

    if claude_assistant_msgs and any(
        bool(entry.get("split_tool_frames")) for entry in claude_assistant_msgs.values()
    ):
        total_turns = len(claude_assistant_msgs)

    # Finalize Codex turn.completed cumulative guard
    if codex_turn_snaps:
        is_codex = tool_norm in _CODEX_TOOLS or saw_codex_schema
        is_monotonic_cumulative = len(codex_turn_snaps) > 1 and is_codex and all(
            codex_turn_snaps[i][0] >= codex_turn_snaps[i - 1][0]
            and codex_turn_snaps[i][2] >= codex_turn_snaps[i - 1][2]
            and codex_turn_snaps[i][5] >= codex_turn_snaps[i - 1][5]
            for i in range(1, len(codex_turn_snaps))
        )
        if is_monotonic_cumulative:
            _raw, u_in, u_cr, u_cw, u_c1h, u_out, u_think = codex_turn_snaps[-1]
            s_uncached += u_in
            s_cache_read += u_cr
            s_cache_create += u_cw
            s_cache_create_1h += u_c1h
            s_out += u_out
            s_think += u_think
            s_has_usage = True
        else:
            for _raw, u_in, u_cr, u_cw, u_c1h, u_out, u_think in codex_turn_snaps:
                s_uncached += u_in
                s_cache_read += u_cr
                s_cache_create += u_cw
                s_cache_create_1h += u_c1h
                s_out += u_out
                s_think += u_think
                s_has_usage = True
                s_turn_records.append((u_in + u_cr + u_cw, u_cr))

    # 2. Parse linked transcripts (stdout conversation_id preferred; fallback to transcript_path / host session)
    transcripts_to_parse: list[Path] = list(stdout_transcript_paths)
    if not transcripts_to_parse and transcript_path is not None:
        fallback_p = Path(transcript_path)
        if fallback_p.exists():
            transcripts_to_parse.append(fallback_p)
    if not transcripts_to_parse and allow_host_transcript_lookup and not s_has_usage:
        for sid in reversed(claude_session_ids):
            found_cl = _find_claude_session_transcript(sid)
            if found_cl is not None:
                transcripts_to_parse.append(found_cl)
                break
        if not transcripts_to_parse:
            for tid in reversed(codex_thread_ids):
                found_cx = _find_codex_rollout_transcript(tid)
                if found_cx is not None:
                    transcripts_to_parse.append(found_cx)
                    break

    parsed_transcripts: set[Path] = set()
    parsed_step_transcript = False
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

        t_claude_assistants: dict[tuple[str, str], dict[str, Any]] = {}
        t_claude_seq = 0
        last_rollout_total_usage: dict[str, Any] | None = None
        prev_rollout_pair: tuple[str, str] | None = None
        rollout_last_usages: list[dict[str, Any]] = []

        for t_line in raw_lines:
            if not t_line.strip():
                continue
            try:
                t_obj = json.loads(t_line)
            except json.JSONDecodeError:
                continue
            if not isinstance(t_obj, dict):
                continue

            t_type_raw = t_obj.get("type")

            # Codex rollout token_count / response_item handling
            tc_info: dict[str, Any] | None = None
            if t_type_raw == "event_msg" and isinstance(t_obj.get("payload"), dict):
                payload = t_obj["payload"]
                if payload.get("type") == "token_count" and isinstance(payload.get("info"), dict):
                    tc_info = payload["info"]
            elif t_type_raw == "token_count" and isinstance(t_obj.get("info"), dict):
                tc_info = t_obj["info"]

            if tc_info is not None:
                tot_u = tc_info.get("total_token_usage")
                last_u = tc_info.get("last_token_usage")
                sig = (
                    json.dumps(tot_u, sort_keys=True) if isinstance(tot_u, dict) else "",
                    json.dumps(last_u, sort_keys=True) if isinstance(last_u, dict) else "",
                )
                if sig != prev_rollout_pair:
                    prev_rollout_pair = sig
                    rollout_api_turns += 1
                    if isinstance(tot_u, dict):
                        last_rollout_total_usage = tot_u
                    if isinstance(last_u, dict):
                        rollout_last_usages.append(last_u)
                continue

            if t_type_raw == "response_item" and isinstance(t_obj.get("payload"), dict):
                r_payload = t_obj["payload"]
                rp_type = r_payload.get("type")
                if rp_type in ("function_call", "custom_tool_call", "local_shell_call"):
                    rollout_api_turns += 1
                    r_name = r_payload.get("name")
                    if isinstance(r_name, str) and r_name:
                        _record_tool_call(t_tool_calls, r_name, adapter_tool=tool or "codex")
                elif rp_type == "function_call_output":
                    if _HOOK_DENIAL_RE.search(str(r_payload.get("output") or "")):
                        transcript_hook_denials += 1
                continue

            # Claude session JSONL assistant/user lines
            if t_type_raw == "assistant" and isinstance(t_obj.get("message"), dict):
                t_claude_seq += 1
                _merge_claude_assistant_message(t_claude_assistants, t_obj["message"], t_claude_seq)
                continue

            if t_type_raw == "user" and isinstance(t_obj.get("message"), dict):
                u_content = t_obj["message"].get("content")
                if isinstance(u_content, list):
                    for block in u_content:
                        if isinstance(block, dict) and block.get("type") == "tool_result":
                            if block.get("is_error") is True:
                                errors_triggered += 1
                                raw_err = block.get("content")
                                if isinstance(raw_err, str):
                                    err_text = raw_err
                                elif isinstance(raw_err, list):
                                    err_text = " ".join(
                                        str(part.get("text") or "")
                                        for part in raw_err
                                        if isinstance(part, dict)
                                    )
                                else:
                                    err_text = ""
                                if err_text and _HOOK_DENIAL_RE.search(err_text):
                                    transcript_hook_denials += 1
                            elif errors_triggered > errors_resolved:
                                errors_resolved += 1
                continue

            if (
                "step_index" in t_obj
                or t_type_raw in ("PLANNER_RESPONSE", "USER_INPUT", "GENERIC")
                or (
                    isinstance(t_obj.get("status"), str)
                    and t_obj["status"].upper() in ("DONE", "ERROR", "CANCELED", "RUNNING")
                )
            ):
                parsed_step_transcript = True

            if t_type_raw == "PLANNER_RESPONSE":
                transcript_turns += 1

            u_in, u_cr, u_cw, u_c1h, u_out, u_think, has_u = _extract_usage_from_mapping(
                t_obj, tool=tool
            )
            if not has_u and isinstance(t_obj.get("usage"), dict):
                u_in, u_cr, u_cw, u_c1h, u_out, u_think, has_u = _extract_usage_from_mapping(
                    t_obj["usage"], tool=tool
                )
            if has_u:
                t_uncached += u_in
                t_cache_read += u_cr
                t_cache_create += u_cw
                t_cache_create_1h += u_c1h
                t_out += u_out
                t_think += u_think
                t_has_usage = True
                if t_type_raw == "PLANNER_RESPONSE":
                    t_turn_records.append((u_in + u_cr + u_cw, u_cr))

            for tc in t_obj.get("tool_calls") or []:
                if isinstance(tc, dict):
                    _record_tool_call(t_tool_calls, tc.get("name"), adapter_tool=tool)
                    args = tc.get("arguments") or tc.get("args") or {}
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except json.JSONDecodeError:
                            args = {}
                    if isinstance(args, dict):
                        _extract_paths_from_mapping(args, inspected_set, worktree_prefixes)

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

        if t_claude_assistants:
            transcript_turns = max(transcript_turns, len(t_claude_assistants))
            ta_in, ta_cr, ta_cw, ta_c1h, ta_out, ta_think, ta_has = _collect_claude_assistant_totals(
                t_claude_assistants,
                tool=tool,
                adapter_tool=tool or "claude-code",
                inspected_set=inspected_set,
                worktree_prefixes=worktree_prefixes,
                tool_calls=t_tool_calls,
                turn_records=t_turn_records,
            )
            if ta_has:
                t_uncached += ta_in
                t_cache_read += ta_cr
                t_cache_create += ta_cw
                t_cache_create_1h += ta_c1h
                t_out += ta_out
                t_think += ta_think
                t_has_usage = True

        if last_rollout_total_usage is not None or rollout_last_usages:
            cx_tool = tool or "codex"
            for lu in rollout_last_usages:
                lu_in, lu_cr, lu_cw, lu_c1h, lu_out, lu_think, lu_has = _extract_usage_from_mapping(
                    lu, tool=cx_tool
                )
                if lu_has:
                    t_turn_records.append((lu_in + lu_cr + lu_cw, lu_cr))
                    if last_rollout_total_usage is None:
                        t_uncached += lu_in
                        t_cache_read += lu_cr
                        t_cache_create += lu_cw
                        t_cache_create_1h += lu_c1h
                        t_out += lu_out
                        t_think += lu_think
                        t_has_usage = True
            if last_rollout_total_usage is not None:
                tu_in, tu_cr, tu_cw, tu_c1h, tu_out, tu_think, tu_has = _extract_usage_from_mapping(
                    last_rollout_total_usage, tool=cx_tool
                )
                if tu_has:
                    t_uncached += tu_in
                    t_cache_read += tu_cr
                    t_cache_create += tu_cw
                    t_cache_create_1h += tu_c1h
                    t_out += tu_out
                    t_think += tu_think
                    t_has_usage = True

    if parsed_step_transcript or transcript_hook_denials > 0:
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
    cache_creation_1h_tokens = 0
    completion_tokens = 0
    thinking_tokens = 0
    telemetry_source = "estimated"

    if tool_exit_code == 127:
        telemetry_source = "missing"
    elif s_has_usage and s_cache_read > 0:
        uncached_input_tokens = s_uncached
        cache_read_tokens = s_cache_read
        cache_creation_tokens = s_cache_create
        cache_creation_1h_tokens = s_cache_create_1h
        completion_tokens = s_out
        thinking_tokens = s_think
        telemetry_source = "native"
    elif s_has_usage and s_cache_read == 0 and t_has_usage and t_cache_read > 0:
        uncached_input_tokens = t_uncached
        cache_read_tokens = t_cache_read
        cache_creation_tokens = t_cache_create
        cache_creation_1h_tokens = t_cache_create_1h
        completion_tokens = max(t_out, s_out)
        thinking_tokens = t_think if t_out >= s_out else s_think
        telemetry_source = "transcript"
    elif s_has_usage:
        uncached_input_tokens = s_uncached
        cache_read_tokens = s_cache_read
        cache_creation_tokens = s_cache_create
        cache_creation_1h_tokens = s_cache_create_1h
        completion_tokens = s_out
        thinking_tokens = s_think
        telemetry_source = "native"
    elif t_has_usage:
        uncached_input_tokens = t_uncached
        cache_read_tokens = t_cache_read
        cache_creation_tokens = t_cache_create
        cache_creation_1h_tokens = t_cache_create_1h
        completion_tokens = t_out
        thinking_tokens = t_think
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

    total_turns = max(total_turns, transcript_turns, codex_action_item_turns, rollout_api_turns)
    if total_turns == 0:
        total_turns = 0 if tool_exit_code == 127 else max(1, len(edited_files) or 1)

    # Per-turn context trajectory & passive lower-bound cache-write delta
    if t_turn_records and (telemetry_source == "transcript" or len(t_turn_records) >= len(s_turn_records)):
        active_turns = t_turn_records
    else:
        active_turns = s_turn_records
    turn1_prompt_tokens = active_turns[0][0] if active_turns else 0
    peak_prompt_tokens = max((p for p, _ in active_turns), default=0)
    cr_deltas = sum(
        max(0, active_turns[i][1] - active_turns[i - 1][1]) for i in range(1, len(active_turns))
    )
    raw_est_cw_bound = min(uncached_input_tokens, cr_deltas)

    # Canonical tool-call mix (prefer active source without double-counting)
    if telemetry_source == "transcript" and sum(t_tool_calls.values()) > 0:
        active_tool_calls = t_tool_calls
    elif sum(s_tool_calls.values()) > 0:
        active_tool_calls = s_tool_calls
    else:
        active_tool_calls = t_tool_calls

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

    provider_cost_usd = (
        provider_total_cost
        if provider_total_cost is not None
        else (provider_step_cost_sum if has_step_cost else None)
    )
    repriced = reprice_telemetry_totals(
        model=model,
        uncached_input_tokens=uncached_input_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_creation_tokens=cache_creation_tokens,
        cache_creation_1h_tokens=cache_creation_1h_tokens,
        completion_tokens=completion_tokens,
        telemetry_source=telemetry_source,
        provider_cost_usd=provider_cost_usd,
        estimated_cache_write_tokens=raw_est_cw_bound,
        pricing_override=pricing_override,
        custom_pricing_catalog=custom_pricing_catalog,
        estimate_unmeasured_cache_writes=estimate_unmeasured_cache_writes,
        cache_write_ttl=cache_write_ttl,
        custom_submodel_cost_usd=custom_submodel_cost_usd,
    )

    prompt_tokens = int(repriced["prompt_tokens"])
    uncached_input_tokens = int(repriced["uncached_input_tokens"])
    cache_read_tokens = int(repriced["cache_read_tokens"])
    cache_creation_tokens = int(repriced["cache_creation_tokens"])
    cache_creation_1h_tokens = int(repriced["cache_creation_1h_tokens"])
    cache_hit_rate = round(cache_read_tokens / float(prompt_tokens), 4) if prompt_tokens > 0 else 0.0
    token_ratio = (
        round(prompt_tokens / float(completion_tokens), 2)
        if completion_tokens > 0
        else float(prompt_tokens)
    )

    return {
        "total_turns": total_turns,
        "patch_application_failures": patch_failures,
        "files_inspected": files_inspected,
        "files_edited": len(edited_files),
        "file_relevance_precision": precision,
        "error_self_correction_ratio": self_correction,
        "hook_denials": hook_denials,
        "tool_calls_read": int(active_tool_calls.get("read", 0)),
        "tool_calls_edit": int(active_tool_calls.get("edit", 0)),
        "tool_calls_bash": int(active_tool_calls.get("bash", 0)),
        "tool_calls_other": int(active_tool_calls.get("other", 0)),
        "prompt_tokens": prompt_tokens,
        "uncached_input_tokens": uncached_input_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_creation_tokens": cache_creation_tokens,
        "cache_creation_1h_tokens": cache_creation_1h_tokens,
        "cache_hit_rate": cache_hit_rate,
        "completion_tokens": completion_tokens,
        "thinking_tokens": thinking_tokens,
        "turn1_prompt_tokens": turn1_prompt_tokens,
        "peak_prompt_tokens": peak_prompt_tokens,
        "cache_write_unmeasured": bool(repriced["cache_write_unmeasured"]),
        "estimated_cache_write_tokens": int(repriced["estimated_cache_write_tokens"]),
        "token_in_out_ratio": token_ratio,
        "estimated_cost_usd": float(repriced["estimated_cost_usd"]),
        "telemetry_source": telemetry_source,
        "cost_source": str(repriced["cost_source"]),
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
