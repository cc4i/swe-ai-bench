"""Quality-first Hybrid Hunk-Indexed Commit Slicer and anti-leakage verification gate."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import json
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import subprocess
import tempfile
from typing import Any

from swe_ai_bench.adapters import create_adapter
from swe_ai_bench.miner import (
    DEFAULT_SLICE_MODEL,
    DEFAULT_SLICE_TOOL,
    TaskLoader,
    _classify_category,
    _count_diff_changed_lines,
    _count_test_added_code_lines,
    _extract_test_cli_flags,
    _extract_test_contract_literals,
    _grade_difficulty_and_effort,
    _has_binary_or_missing_hunks,
    _infer_test_cmd,
    _parse_raw_diff_entries,
    _scan_existing_tasks,
    _strip_git_trailers,
    _strip_verification_stat_lines,
    _unquote_git_path,
    classify_changed_path,
)
from swe_ai_bench.models import MatrixEntry, TaskSpec
from swe_ai_bench.refiner import (
    _format_retry_feedback,
    _unwrap_outer_markdown_fence,
    extract_public_contracts_from_diff,
    extract_synthesized_markdown,
    filter_test_code_diff,
    verify_synthesized_prompt,
)
from swe_ai_bench.sandbox import IsolatedGlobalAgentEnv, WorktreeSandbox, _clean_git_env, _resolve_safe_worktree_target

_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")
_SLICE_ID_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
_SRC_HUNK_ID_RE = re.compile(r"^H[0-9]+$")
_TEST_HUNK_ID_RE = re.compile(r"^T[0-9]+$")
_JSON_FENCE_OPEN_RE = re.compile(r"^(`{3,})\s*(json)?\s*$", re.IGNORECASE)
_JSON_FENCE_CLOSE_RE = re.compile(r"^(`{3,})\s*$")
_ALLOWED_SLICE_KEYS: frozenset[str] = frozenset(
    {"slice_id", "title", "category", "target_difficulty", "src_selections", "test_selections", "prompt_md"}
)
_ALLOWED_SELECTION_KEYS: frozenset[str] = frozenset({"hunk_id", "line_indices"})
_ALLOWED_CATEGORIES: frozenset[str] = frozenset({"bugfix", "feature", "refactor"})


def _is_non_bool_int(val: Any) -> bool:
    return not isinstance(val, bool) and isinstance(val, int)


@dataclass(frozen=True)
class IndexedHunk:
    """Single unified-diff hunk with 1-based local changed-line indices."""

    hunk_id: str
    file_path: str
    is_test: bool
    old_start: int
    new_start: int
    header: str
    changed_lines: tuple[tuple[int, str, str], ...]
    raw_patch_lines: tuple[str, ...]


@dataclass(frozen=True)
class SliceConfig:
    """Configuration controlling isolated LLM commit slicing and verification."""

    tool: str = DEFAULT_SLICE_TOOL
    model: str = DEFAULT_SLICE_MODEL
    command_template: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    timeout_seconds: int = 180
    max_attempts: int = 2
    max_slices_per_commit: int = 3
    target_difficulties: tuple[str, ...] = ("Easy", "Medium")
    verify_cmd: tuple[str, ...] | None = None
    verify_timeout: int = 120
    dry_run: bool = False
    overwrite: bool = False
    min_src_lines: int = 5
    max_src_lines: int = 120
    max_src_files: int = 4
    max_hunks: int = 14
    max_test_added_lines: int = 1000


@dataclass(frozen=True)
class VerifiedSlice:
    """Oracle- and anti-leakage-verified task slice reconstructed via git diff."""

    slice_id: str
    title: str
    category: str
    difficulty: str
    effort_score: int
    effective_src_lines: int
    recommended_timeout_seconds: int
    src_files: tuple[str, ...]
    test_code_files: tuple[str, ...]
    src_lines: int
    hunk_count: int
    test_added_lines: int
    src_diff: str
    test_diff: str
    prompt_md: str
    parent_sha: str
    parent_parent_sha: str
    test_cmd: tuple[str, ...] | None
    slicer_model: str


@dataclass
class SliceSummary:
    """Structured result returned by CommitSlicer.slice_commit()."""

    parent_commit: str
    slices: list[VerifiedSlice] = field(default_factory=list)
    rejected_reasons: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def validate_slice_config(config: SliceConfig, repo_path: Path) -> None:
    """Validate SliceConfig fields, tool adapter support, and repository safety."""
    if not repo_path.exists():
        raise FileNotFoundError(f"Repository path not found: {repo_path}")
    if not repo_path.is_dir():
        raise ValueError(f"Repository path is not a directory: {repo_path}")

    git_check = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"],
        cwd=repo_path,
        env=_clean_git_env(),
        capture_output=True,
        text=True,
    )
    if git_check.returncode != 0 or git_check.stdout.strip().lower() != "true":
        raise ValueError(f"Path is not a valid Git repository: {repo_path}")

    if not config.model or not config.model.strip():
        raise ValueError("--model must be a non-empty string for slice-tasks.")
    if not _is_non_bool_int(config.timeout_seconds) or not (1 <= config.timeout_seconds <= 86400):
        raise ValueError("--timeout must be an integer between 1 and 86400.")
    if not _is_non_bool_int(config.max_attempts) or not (1 <= config.max_attempts <= 5):
        raise ValueError("--max-attempts must be an integer between 1 and 5.")
    if not _is_non_bool_int(config.max_slices_per_commit) or not (1 <= config.max_slices_per_commit <= 10):
        raise ValueError("--max-slices must be an integer between 1 and 10.")
    if not _is_non_bool_int(config.verify_timeout) or not (1 <= config.verify_timeout <= 3600):
        raise ValueError("--verify-timeout must be an integer between 1 and 3600.")
    if not _is_non_bool_int(config.min_src_lines) or config.min_src_lines < 1:
        raise ValueError("min_src_lines must be >= 1.")
    if not _is_non_bool_int(config.max_src_lines) or config.max_src_lines < config.min_src_lines:
        raise ValueError("max_src_lines must be >= min_src_lines.")
    if not _is_non_bool_int(config.max_src_files) or config.max_src_files < 1:
        raise ValueError("max_src_files must be >= 1.")
    if not _is_non_bool_int(config.max_hunks) or config.max_hunks < 1:
        raise ValueError("max_hunks must be >= 1.")
    if not _is_non_bool_int(config.max_test_added_lines) or config.max_test_added_lines < 1:
        raise ValueError("max_test_added_lines must be >= 1.")
    if not config.target_difficulties or any(t not in ("Easy", "Medium") for t in config.target_difficulties):
        raise ValueError("target_difficulties must be non-empty subset of ('Easy', 'Medium').")
    if config.verify_cmd is not None:
        if len(config.verify_cmd) == 0 or any(not tok.strip() for tok in config.verify_cmd):
            raise ValueError("--verify-cmd must be a non-empty command.")

    create_adapter(
        MatrixEntry(
            tool=config.tool,
            model=config.model,
            command_template=config.command_template,
            env=dict(config.env),
        )
    )


def _strip_optional_json_fence(text: str) -> str:
    stripped = text.strip()
    if not stripped:
        return ""
    lines = stripped.splitlines()
    if len(lines) >= 2:
        m_open = _JSON_FENCE_OPEN_RE.match(lines[0].strip())
        m_close = _JSON_FENCE_CLOSE_RE.match(lines[-1].strip())
        if m_open and m_close and len(m_close.group(1)) >= len(m_open.group(1)):
            return "\n".join(lines[1:-1]).strip()
    unwrapped = _unwrap_outer_markdown_fence(stripped)
    return unwrapped.strip()


def _extract_slice_plan_json(
    stdout: str,
    transcript_path: str | Path | None = None,
) -> dict[str, Any] | None:
    """Extract CommitSlicePlan JSON from raw stdout, dict envelopes, or agent transcripts."""
    direct_text = _strip_optional_json_fence(stdout or "")
    if direct_text.startswith("{") and direct_text.endswith("}"):
        try:
            obj = json.loads(direct_text)
        except json.JSONDecodeError:
            obj = None
        if isinstance(obj, dict):
            if "slices" in obj:
                return obj
            for env_key in ("result", "response", "output", "content"):
                sub = obj.get(env_key)
                if isinstance(sub, dict) and "slices" in sub:
                    return sub

    extracted = extract_synthesized_markdown(stdout or "", transcript_path=transcript_path)
    if not extracted:
        return None
    cand_text = _strip_optional_json_fence(extracted)
    if cand_text.startswith("{") and cand_text.endswith("}"):
        try:
            parsed = json.loads(cand_text)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            if "slices" in parsed:
                return parsed
            for env_key in ("result", "response", "output", "content"):
                sub = parsed.get(env_key)
                if isinstance(sub, dict) and "slices" in sub:
                    return sub
    # Recover single JSON fence inside surrounding prose if present.
    m_fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", extracted, flags=re.DOTALL | re.IGNORECASE)
    if m_fenced:
        try:
            parsed = json.loads(m_fenced.group(1))
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict) and "slices" in parsed:
            return parsed
    return None


def _is_safe_commit_rel_path(path_str: str, allowed_paths: set[str]) -> bool:
    if not path_str or "\x00" in path_str or path_str.startswith("/"):
        return False
    p = PurePosixPath(path_str)
    if p.is_absolute() or ".." in p.parts:
        return False
    return path_str in allowed_paths


def _parse_diff_hunks(
    diff_text: str,
    *,
    prefix: str,
    is_test: bool,
) -> list[IndexedHunk]:
    """Parse unified git diff output into sequentially indexed IndexedHunk records."""
    hunks: list[IndexedHunk] = []
    in_header = False
    cur_old: str | None = None
    cur_new: str | None = None
    cur_file: str | None = None
    cur_header: str | None = None
    cur_old_start = 0
    cur_new_start = 0
    cur_raw_lines: list[str] = []
    cur_changed: list[tuple[int, str, str]] = []
    hunk_counter = 0
    line_idx = 0

    def _flush_hunk() -> None:
        nonlocal cur_header, cur_raw_lines, cur_changed, hunk_counter
        if cur_file is None or cur_header is None:
            cur_header = None
            cur_raw_lines = []
            cur_changed = []
            return
        hunk_counter += 1
        hunks.append(
            IndexedHunk(
                hunk_id=f"{prefix}{hunk_counter}",
                file_path=cur_file,
                is_test=is_test,
                old_start=cur_old_start,
                new_start=cur_new_start,
                header=cur_header,
                changed_lines=tuple(cur_changed),
                raw_patch_lines=tuple(cur_raw_lines),
            )
        )
        cur_header = None
        cur_raw_lines = []
        cur_changed = []

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            _flush_hunk()
            in_header = True
            cur_old = None
            cur_new = None
            cur_file = None
            continue
        m_hunk = _HUNK_HEADER_RE.match(line)
        if m_hunk:
            _flush_hunk()
            in_header = False
            cur_file = cur_new or cur_old
            cur_old_start = int(m_hunk.group(1))
            cur_new_start = int(m_hunk.group(3))
            cur_header = line
            cur_raw_lines = []
            cur_changed = []
            line_idx = 0
            continue
        if in_header:
            if line.startswith("--- "):
                raw = _unquote_git_path(line[4:])
                if raw != "/dev/null":
                    cur_old = raw[2:] if raw.startswith("a/") else raw
            elif line.startswith("+++ "):
                raw = _unquote_git_path(line[4:])
                if raw != "/dev/null":
                    cur_new = raw[2:] if raw.startswith("b/") else raw
            continue
        if cur_header is None:
            continue
        if line.startswith("+") and not line.startswith("+++"):
            line_idx += 1
            cur_changed.append((line_idx, "+", line[1:]))
            cur_raw_lines.append(line)
        elif line.startswith("-") and not line.startswith("---"):
            line_idx += 1
            cur_changed.append((line_idx, "-", line[1:]))
            cur_raw_lines.append(line)
        elif line.startswith(" ") or line == "\\ No newline at end of file":
            cur_raw_lines.append(line)

    _flush_hunk()
    return hunks


def _diff_line_multiset_by_file(diff_text: str) -> dict[str, Counter[tuple[str, str]]]:
    """Build per-file multiset counts of non-header ('+' / '-', line_text) changes."""
    by_file: dict[str, Counter[tuple[str, str]]] = {}
    in_header = False
    cur_old: str | None = None
    cur_new: str | None = None
    cur_file: str | None = None

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            in_header = True
            cur_old = None
            cur_new = None
            cur_file = None
            continue
        if line.startswith("@@ "):
            in_header = False
            cur_file = cur_new or cur_old
            if cur_file:
                by_file.setdefault(cur_file, Counter())
            continue
        if in_header:
            if line.startswith("--- "):
                raw = _unquote_git_path(line[4:])
                if raw != "/dev/null":
                    cur_old = raw[2:] if raw.startswith("a/") else raw
            elif line.startswith("+++ "):
                raw = _unquote_git_path(line[4:])
                if raw != "/dev/null":
                    cur_new = raw[2:] if raw.startswith("b/") else raw
            continue
        if cur_file is None:
            continue
        if line.startswith("+") and not line.startswith("+++"):
            by_file[cur_file][("+", line[1:])] += 1
        elif line.startswith("-") and not line.startswith("---"):
            by_file[cur_file][("-", line[1:])] += 1
    return by_file


def _is_multiset_subset(
    candidate_map: dict[str, Counter[tuple[str, str]]],
    parent_map: dict[str, Counter[tuple[str, str]]],
) -> bool:
    for file_path, cand_counts in candidate_map.items():
        parent_counts = parent_map.get(file_path)
        if parent_counts is None:
            return False
        for key, cnt in cand_counts.items():
            if cnt > parent_counts.get(key, 0):
                return False
    return True


def _validate_selection_list(
    raw_sels: Any,
    *,
    id_regex: re.Pattern[str],
    hunk_lookup: dict[str, IndexedHunk],
    allowed_paths: set[str],
) -> tuple[list[tuple[IndexedHunk, set[int]]], str | None]:
    if not isinstance(raw_sels, list) or len(raw_sels) == 0:
        return [], "schema_empty_selections"
    parsed: list[tuple[IndexedHunk, set[int]]] = []
    seen_hunk_ids: set[str] = set()
    for item in raw_sels:
        if not isinstance(item, dict) or not set(item.keys()).issubset(_ALLOWED_SELECTION_KEYS):
            return [], "schema_invalid_selection_object"
        hid = item.get("hunk_id")
        if not isinstance(hid, str) or not id_regex.fullmatch(hid):
            return [], "schema_invalid_hunk_id"
        if hid in seen_hunk_ids:
            return [], "duplicate_hunk_id"
        hunk = hunk_lookup.get(hid)
        if hunk is None:
            return [], "unknown_hunk_id"
        if not _is_safe_commit_rel_path(hunk.file_path, allowed_paths):
            return [], "unsafe_or_unknown_path"
        seen_hunk_ids.add(hid)

        raw_indices = item.get("line_indices")
        max_idx = len(hunk.changed_lines)
        if raw_indices is None:
            selected_indices = {idx for idx, _op, _txt in hunk.changed_lines}
        else:
            if not isinstance(raw_indices, list) or len(raw_indices) == 0:
                return [], "invalid_line_indices"
            selected_indices = set()
            for idx_val in raw_indices:
                if not _is_non_bool_int(idx_val) or not (1 <= idx_val <= max_idx):
                    return [], "out_of_range_line_index"
                if idx_val in selected_indices:
                    return [], "duplicate_line_index"
                selected_indices.add(idx_val)
        parsed.append((hunk, selected_indices))
    return parsed, None


def _validate_slice_entry(
    raw_entry: Any,
    *,
    src_lookup: dict[str, IndexedHunk],
    test_lookup: dict[str, IndexedHunk],
    allowed_paths: set[str],
    max_slices_seen: set[str],
) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(raw_entry, dict):
        return None, "schema_invalid_slice_object"
    req_keys = set(_ALLOWED_SLICE_KEYS)
    if set(raw_entry.keys()) != req_keys:
        return None, "schema_unexpected_or_missing_keys"

    slice_id = raw_entry.get("slice_id")
    title = raw_entry.get("title")
    category = raw_entry.get("category")
    target_diff = raw_entry.get("target_difficulty")
    prompt_md = raw_entry.get("prompt_md")

    if not isinstance(slice_id, str) or not _SLICE_ID_RE.fullmatch(slice_id):
        return None, "schema_invalid_slice_id"
    if slice_id in max_slices_seen:
        return None, "duplicate_slice_id"
    if not isinstance(title, str) or not (5 <= len(title.strip()) <= 120):
        return None, "schema_invalid_title"
    if category not in _ALLOWED_CATEGORIES:
        return None, "schema_invalid_category"
    if target_diff not in ("Easy", "Medium"):
        return None, "schema_invalid_target_difficulty"
    if not isinstance(prompt_md, str) or len(prompt_md.strip()) < 200:
        return None, "schema_invalid_prompt_md"

    src_sels, err_s = _validate_selection_list(
        raw_entry.get("src_selections"),
        id_regex=_SRC_HUNK_ID_RE,
        hunk_lookup=src_lookup,
        allowed_paths=allowed_paths,
    )
    if err_s is not None:
        return None, err_s

    test_sels, err_t = _validate_selection_list(
        raw_entry.get("test_selections"),
        id_regex=_TEST_HUNK_ID_RE,
        hunk_lookup=test_lookup,
        allowed_paths=allowed_paths,
    )
    if err_t is not None:
        return None, err_t

    max_slices_seen.add(slice_id)
    return {
        "slice_id": slice_id,
        "title": title.strip(),
        "category": category,
        "target_difficulty": target_diff,
        "src_selections": src_sels,
        "test_selections": test_sels,
        "prompt_md": prompt_md.strip() + "\n",
    }, None


def _reconstruct_single_file_from_hunks(
    base_lines: list[str],
    hunk_items: list[tuple[IndexedHunk, set[int]]],
    *,
    file_status: str,
    total_file_hunks: int,
) -> tuple[str | None, bool]:
    """Reconstruct target file text (or None when full-file delete) from selected hunk/line edits."""
    ordered = sorted(hunk_items, key=lambda pair: (pair[0].old_start, pair[0].new_start))
    out_lines: list[str] = []
    cursor = 0
    all_deleted = (
        file_status == "D"
        and len(ordered) == total_file_hunks
        and all(
            len(sel_set) == len(h.changed_lines)
            for h, sel_set in ordered
        )
    )

    for hunk, sel_set in ordered:
        hdr_match = _HUNK_HEADER_RE.match(hunk.header)
        old_count = int(hdr_match.group(2)) if hdr_match and hdr_match.group(2) is not None else 1
        if old_count == 0:
            start_idx = hunk.old_start
        else:
            start_idx = max(0, hunk.old_start - 1) if hunk.old_start > 0 else 0
        if start_idx > cursor:
            out_lines.extend(base_lines[cursor:start_idx])
            cursor = start_idx

        lidx = 0
        raw_seq = hunk.raw_patch_lines
        n_raw = len(raw_seq)
        for idx_r, raw in enumerate(raw_seq):
            next_is_no_nl = idx_r + 1 < n_raw and raw_seq[idx_r + 1] == "\\ No newline at end of file"
            if raw == "\\ No newline at end of file":
                continue
            if raw.startswith(" "):
                if cursor < len(base_lines):
                    out_lines.append(base_lines[cursor])
                    cursor += 1
                else:
                    out_lines.append(raw[1:] + ("" if next_is_no_nl else "\n"))
            elif raw.startswith("-"):
                lidx += 1
                if lidx in sel_set:
                    cursor += 1
                else:
                    if cursor < len(base_lines):
                        out_lines.append(base_lines[cursor])
                        cursor += 1
                    else:
                        out_lines.append(raw[1:] + ("" if next_is_no_nl else "\n"))
            elif raw.startswith("+"):
                lidx += 1
                if lidx in sel_set:
                    out_lines.append(raw[1:] + ("" if next_is_no_nl else "\n"))

    if cursor < len(base_lines):
        out_lines.extend(base_lines[cursor:])

    if not out_lines and (all_deleted or (file_status == "D" and base_lines)):
        return None, False
    return "".join(out_lines), True


def write_verified_slices(
    output_dir: Path,
    slices: list[VerifiedSlice],
    *,
    overwrite: bool = False,
) -> list[TaskSpec]:
    """Write VerifiedSlice items into standard v1.7.0 task directories and return TaskSpec list."""
    output_dir.mkdir(parents=True, exist_ok=True)
    if overwrite:
        _existing_shas, existing_sha_dirs, _max_idx = _scan_existing_tasks(output_dir)
        seen_parents: set[str] = set()
        for sl in slices:
            sha7 = sl.parent_sha[:7].lower()
            if sha7 in seen_parents:
                continue
            seen_parents.add(sha7)
            for old_dir in existing_sha_dirs.get(sha7, ()):
                if old_dir.exists():
                    shutil.rmtree(old_dir)

    _remaining_shas, _remaining_dirs, max_existing_idx = _scan_existing_tasks(output_dir)
    start_idx = max_existing_idx + 1

    per_parent_k: dict[str, int] = {}
    written_tasks: list[TaskSpec] = []
    for offset, sl in enumerate(slices):
        idx = start_idx + offset
        k = per_parent_k.get(sl.parent_sha, 0) + 1
        per_parent_k[sl.parent_sha] = k
        task_id = f"TASK-{idx:03d}-{sl.parent_sha[:7]}-s{k}"

        meta_payload = {
            "short_id": f"TASK-{idx:03d}",
            "title": sl.title[:120],
            "difficulty": sl.difficulty,
            "effort_score": int(sl.effort_score),
            "effective_src_lines": int(sl.effective_src_lines),
            "recommended_timeout_seconds": int(sl.recommended_timeout_seconds),
            "summary": sl.title[:240],
            "criteria": (
                f"Pass tests in {', '.join(sl.test_code_files[:3])}"
                f"{' (+more)' if len(sl.test_code_files) > 3 else ''} (exit code 0, 0 regressions)."
            ),
            "files": ", ".join(sl.src_files[:5]) + (" (+more)" if len(sl.src_files) > 5 else ""),
            "category": sl.category,
            "commit_sha": sl.parent_sha,
            "verified": True,
            "warnings": [],
            "prompt_quality": "ready",
            "prompt_gaps": [],
            "prompt_source": "sliced",
            "prompt_synthesizer": sl.slicer_model,
            "task_origin": "sliced_commit",
            "parent_commit": sl.parent_sha,
            "slicer_model": sl.slicer_model,
        }

        task_dir = output_dir / task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        (task_dir / "base_commit.txt").write_text(f"{sl.parent_parent_sha}\n", encoding="utf-8")
        (task_dir / "prompt.md").write_text(sl.prompt_md, encoding="utf-8")
        test_patch_path = task_dir / "test_patch.diff"
        gt_patch_path = task_dir / "ground_truth.diff"
        test_patch_path.write_text(sl.test_diff, encoding="utf-8")
        gt_patch_path.write_text(sl.src_diff, encoding="utf-8")
        (task_dir / "meta.json").write_text(json.dumps(meta_payload, indent=2) + "\n", encoding="utf-8")
        if sl.test_cmd is not None:
            (task_dir / "test_cmd.txt").write_text(shlex.join(sl.test_cmd) + "\n", encoding="utf-8")

        written_tasks.append(
            TaskSpec(
                task_id=task_id,
                base_commit=sl.parent_parent_sha,
                prompt=sl.prompt_md.strip(),
                test_patch_path=test_patch_path,
                ground_truth_patch_path=gt_patch_path,
                relevant_files=list(sl.src_files),
                ground_truth_lines_changed=sl.src_lines,
                test_cmd=list(sl.test_cmd) if sl.test_cmd is not None else None,
                prompt_quality="ready",
                prompt_gaps=[],
                difficulty=sl.difficulty,
                effort_score=sl.effort_score,
                recommended_timeout_seconds=sl.recommended_timeout_seconds,
                task_origin="sliced_commit",
                parent_commit=sl.parent_sha,
                slicer_model=sl.slicer_model,
            )
        )
    return written_tasks


def _format_hunk_index_block(hunks: list[IndexedHunk], label: str) -> str:
    lines: list[str] = [f"### {label}"]
    for h in hunks:
        lines.append(f"- {h.hunk_id} | {h.file_path} | {h.header}")
        for lidx, op, txt in h.changed_lines:
            lines.append(f"  [{lidx}] {op}{txt}")
    return "\n".join(lines)


def _build_slicer_prompt(
    *,
    commit_subject: str,
    commit_body: str,
    src_hunks: list[IndexedHunk],
    test_hunks: list[IndexedHunk],
    config: SliceConfig,
    retry_feedback: list[str],
) -> str:
    target_str = ", ".join(config.target_difficulties)
    parts: list[str] = [
        "You are decomposing a real repository commit into self-contained SWE benchmark slices.",
        "Emit ONLY valid JSON conforming strictly to the CommitSlicePlan schema (no extra keys, no prose outside JSON).",
        "",
        "## Constraints",
        f"- Emit between 1 and {config.max_slices_per_commit} independent slices targeting tiers: {target_str}.",
        f"- Each slice must touch <= {config.max_src_files} production files, <= {config.max_hunks} source hunks, "
        f"<= {config.max_src_lines} effective source lines, and <= {config.max_test_added_lines} test lines.",
        "- Every slice MUST reference ONLY valid hunk IDs from H1..Hk and T1..Tm below (and optional 1-based line_indices).",
        "- Do NOT emit unified diffs or invented code lines; reconstructive patches are built deterministically from your indices.",
        "- Each slice `prompt_md` MUST start with `# <Title>` and contain all 6 exact headings: "
        "`## Problem Context`, `## Requirements`, `## Public API & CLI Contracts`, `## Edge Cases`, `## Acceptance Criteria`, `## Target Scope`.",
        "- NEVER mention test filenames, test basenames, or test function/class names in `prompt_md`; DO specify public symbol names, flags, and exact expected literals tested by that slice.",
        "",
        "## JSON Schema",
        '{"slices": [{"slice_id": "lowercase-slug", "title": "5..120 chars", "category": "bugfix|feature|refactor", '
        '"target_difficulty": "Easy|Medium", "src_selections": [{"hunk_id": "H1", "line_indices": [1, 2]}], '
        '"test_selections": [{"hunk_id": "T1", "line_indices": null}], "prompt_md": "# Title\\n\\n..."}]}',
        "",
        "## Parent Commit Metadata",
        f"Subject: {commit_subject}",
    ]
    if commit_body.strip():
        parts.append(f"Body:\n{commit_body.strip()}")
    parts.extend(
        [
            "",
            _format_hunk_index_block(src_hunks, "Source Hunks (H1..Hk)"),
            "",
            _format_hunk_index_block(test_hunks, "Test Hunks (T1..Tm)"),
        ]
    )
    if retry_feedback:
        parts.extend(["", "## Feedback From Previous Failed Attempt (Fix Every Item)"])
        parts.extend(f"- {fb}" for fb in retry_feedback)
    return "\n".join(parts) + "\n"


class CommitSlicer:
    """Isolated, hunk-indexed commit slicer with deterministic patch assembly and 4 verification gates."""

    def __init__(self, repo_path: Path) -> None:
        self.repo_path = repo_path.resolve()

    def _run_git(
        self,
        args: list[str],
        git_env: dict[str, str],
        *,
        cwd: Path | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=cwd or self.repo_path,
            env=git_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=check,
        )

    def _resolve_commit_details(
        self, commit_ref: str, git_env: dict[str, str]
    ) -> tuple[str, str, str, str]:
        ref = commit_ref.strip()
        if not ref or ref.startswith("-") or any(ch.isspace() for ch in ref) or "\x00" in ref:
            raise ValueError(f"Invalid commit ref {commit_ref!r}.")
        rev = self._run_git(["rev-parse", "--verify", f"{ref}^{{commit}}"], git_env, check=False)
        if rev.returncode != 0:
            raise ValueError(f"Cannot resolve commit ref {commit_ref!r}: {rev.stderr.strip()}")
        commit_sha = rev.stdout.strip()
        meta_out = self._run_git(
            ["log", "-1", "--format=%P%x00%s%x00%b", commit_sha], git_env
        ).stdout
        parts = meta_out.split("\x00", 2)
        parents_str = parts[0].strip() if len(parts) > 0 else ""
        if not parents_str:
            raise ValueError(f"Commit {commit_sha} is a root commit and cannot be sliced.")
        base_sha = parents_str.split()[0]
        subject = parts[1].strip() if len(parts) > 1 else ""
        body = _strip_verification_stat_lines(_strip_git_trailers(parts[2] if len(parts) > 2 else ""))
        return commit_sha, base_sha, subject, body

    def index_commit_hunks(
        self, commit_sha: str
    ) -> tuple[str, list[IndexedHunk], list[IndexedHunk]]:
        """Resolve commit and index source hunks (H1..Hk) and test hunks (T1..Tm)."""
        git_env = _clean_git_env()
        resolved_sha, base_sha, _subj, _body = self._resolve_commit_details(commit_sha, git_env)
        src_hunks, test_hunks, _ctx = self._load_commit_context(resolved_sha, base_sha, git_env)
        return base_sha, src_hunks, test_hunks

    def _load_commit_context(
        self, commit_sha: str, base_sha: str, git_env: dict[str, str]
    ) -> tuple[list[IndexedHunk], list[IndexedHunk], dict[str, Any]]:
        raw_out = self._run_git(["diff", "--raw", "--no-renames", base_sha, commit_sha], git_env).stdout
        has_submodule, raw_entries = _parse_raw_diff_entries(raw_out)
        if has_submodule:
            raise ValueError(f"Commit {commit_sha[:7]} touches submodule entries and cannot be sliced.")

        file_statuses: dict[str, str] = {}
        src_files: list[str] = []
        test_code_files: list[str] = []
        test_all_files: list[str] = []
        for status, path in raw_entries:
            file_statuses[path] = status
            bucket = classify_changed_path(path)
            if bucket == "source_code":
                src_files.append(path)
            elif bucket == "test_code":
                test_code_files.append(path)
                test_all_files.append(path)
            elif bucket == "test_support":
                test_all_files.append(path)

        if not src_files:
            raise ValueError(f"Commit {commit_sha[:7]} has no production source_code changes.")
        if not test_code_files:
            raise ValueError(f"Commit {commit_sha[:7]} has no test_code changes.")

        parent_src_diff = self._run_git(
            ["diff", "--no-renames", base_sha, commit_sha, "--", *src_files], git_env
        ).stdout
        parent_test_diff = self._run_git(
            ["diff", "--no-renames", base_sha, commit_sha, "--", *test_all_files], git_env
        ).stdout

        if _has_binary_or_missing_hunks(parent_src_diff) or _has_binary_or_missing_hunks(parent_test_diff):
            raise ValueError(f"Commit {commit_sha[:7]} contains binary or empty diff hunks.")

        src_hunks = _parse_diff_hunks(parent_src_diff, prefix="H", is_test=False)
        test_hunks = _parse_diff_hunks(parent_test_diff, prefix="T", is_test=True)
        if not src_hunks or not test_hunks:
            raise ValueError(f"Commit {commit_sha[:7]} produced no parseable source or test hunks.")

        ctx = {
            "file_statuses": file_statuses,
            "allowed_paths": set(src_files) | set(test_all_files),
            "parent_multiset": {
                **_diff_line_multiset_by_file(parent_src_diff),
                **_diff_line_multiset_by_file(parent_test_diff),
            },
            "hunk_counts_by_file": Counter(h.file_path for h in (*src_hunks, *test_hunks)),
        }
        return src_hunks, test_hunks, ctx

    def _reconstruct_slice_diffs(
        self,
        *,
        base_sha: str,
        src_selections: list[tuple[IndexedHunk, set[int]]],
        test_selections: list[tuple[IndexedHunk, set[int]]],
        file_statuses: dict[str, str],
        hunk_counts_by_file: Counter[str],
        git_env: dict[str, str],
    ) -> tuple[str, str, list[str], list[str], list[str], str | None]:
        """Reconstruct slice_src_diff and slice_test_diff inside a clean WorktreeSandbox."""
        by_src_file: dict[str, list[tuple[IndexedHunk, set[int]]]] = {}
        for h, sel in src_selections:
            by_src_file.setdefault(h.file_path, []).append((h, sel))
        by_test_file: dict[str, list[tuple[IndexedHunk, set[int]]]] = {}
        for h, sel in test_selections:
            by_test_file.setdefault(h.file_path, []).append((h, sel))

        src_files = sorted(by_src_file.keys())
        test_all_files = sorted(by_test_file.keys())
        test_code_files = [p for p in test_all_files if classify_changed_path(p) == "test_code"]
        if not test_code_files:
            return "", "", [], [], [], "no_test_code_selected"

        with WorktreeSandbox(self.repo_path, base_sha, isolation="none") as sb:
            newly_added: list[str] = []
            for rel_path, items in [*by_src_file.items(), *by_test_file.items()]:
                safe_target = _resolve_safe_worktree_target(sb.worktree_path, rel_path)
                if safe_target is None:
                    return "", "", [], [], [], "unsafe_worktree_target"
                fstatus = file_statuses.get(rel_path, "M")
                if fstatus == "A":
                    base_lines: list[str] = []
                else:
                    show = self._run_git(["show", f"{base_sha}:{rel_path}"], git_env, check=False)
                    base_lines = show.stdout.splitlines(keepends=True) if show.returncode == 0 else []
                rebuilt, exists_after = _reconstruct_single_file_from_hunks(
                    base_lines,
                    items,
                    file_status=fstatus,
                    total_file_hunks=hunk_counts_by_file[rel_path],
                )
                if not exists_after or rebuilt is None:
                    safe_target.unlink(missing_ok=True)
                else:
                    safe_target.parent.mkdir(parents=True, exist_ok=True)
                    safe_target.write_text(rebuilt, encoding="utf-8")
                    if fstatus == "A":
                        newly_added.append(rel_path)

            if newly_added:
                self._run_git(["add", "-N", "--", *newly_added], git_env, cwd=sb.worktree_path)

            slice_src_diff = self._run_git(
                ["diff", "--no-renames", "--", *src_files], git_env, cwd=sb.worktree_path
            ).stdout
            slice_test_diff = self._run_git(
                ["diff", "--no-renames", "--", *test_all_files], git_env, cwd=sb.worktree_path
            ).stdout

        return slice_src_diff, slice_test_diff, src_files, test_code_files, test_all_files, None

    def _verify_slice_candidate(
        self,
        *,
        validated: dict[str, Any],
        commit_sha: str,
        base_sha: str,
        commit_subject: str,
        ctx: dict[str, Any],
        config: SliceConfig,
        git_env: dict[str, str],
    ) -> tuple[VerifiedSlice | None, str | None, list[str]]:
        file_statuses: dict[str, str] = ctx["file_statuses"]
        parent_multiset: dict[str, Counter[tuple[str, str]]] = ctx["parent_multiset"]
        hunk_counts_by_file: Counter[str] = ctx["hunk_counts_by_file"]

        src_diff, test_diff, src_files, test_code_files, test_all_files, err_recon = (
            self._reconstruct_slice_diffs(
                base_sha=base_sha,
                src_selections=validated["src_selections"],
                test_selections=validated["test_selections"],
                file_statuses=file_statuses,
                hunk_counts_by_file=hunk_counts_by_file,
                git_env=git_env,
            )
        )
        if err_recon is not None:
            return None, err_recon, [f"slice `{validated['slice_id']}`: reconstruction error ({err_recon})"]
        if not src_diff.strip() or not test_diff.strip():
            return None, "empty_reconstructed_diff", [
                f"slice `{validated['slice_id']}`: reconstructed src_diff or test_diff was empty"
            ]

        # Gate 1: Strict per-file (op, line_text) multiset subset check
        slice_multiset = {
            **_diff_line_multiset_by_file(src_diff),
            **_diff_line_multiset_by_file(test_diff),
        }
        if not _is_multiset_subset(slice_multiset, parent_multiset):
            return None, "line_subset_violation", [
                f"slice `{validated['slice_id']}`: diff lines exceeded parent commit multiset"
            ]

        # Gate 2: Scope & Target-Tier Gate
        src_lines = _count_diff_changed_lines(src_diff)
        hunk_count = sum(1 for ln in src_diff.splitlines() if ln.startswith("@@ "))
        test_code_diff = filter_test_code_diff(test_diff)
        test_added_lines = _count_test_added_code_lines(test_code_diff)
        difficulty, effort_score, effective_src_lines, rec_timeout = _grade_difficulty_and_effort(
            src_lines, src_files, src_diff
        )
        if difficulty not in config.target_difficulties:
            return None, "tier_mismatch", [
                f"slice `{validated['slice_id']}`: graded {difficulty!r} (expected {config.target_difficulties}); make slice smaller"
            ]
        if (
            src_lines < config.min_src_lines
            or effective_src_lines > config.max_src_lines
            or len(src_files) > config.max_src_files
            or hunk_count > config.max_hunks
            or test_added_lines < 1
            or test_added_lines > config.max_test_added_lines
        ):
            return None, "slice_size_bounds", [
                f"slice `{validated['slice_id']}`: size bounds exceeded (eff={effective_src_lines}, files={len(src_files)}, hunks={hunk_count}, test+={test_added_lines})"
            ]

        # Gate 3: Sandbox fail-on-base + pass-on-oracle
        verify_cmd = (
            list(config.verify_cmd)
            if config.verify_cmd is not None
            else _infer_test_cmd(
                self.repo_path,
                commit_sha,
                test_code_files,
                file_statuses,
                git_env,
            )
        )
        if verify_cmd is None:
            return None, "verify_no_test_cmd", [
                f"slice `{validated['slice_id']}`: unable to infer test command for {test_code_files}"
            ]

        with tempfile.TemporaryDirectory(prefix="swe_slice_verify_") as tmp_dir:
            td = Path(tmp_dir)
            test_patch_file = td / "test_patch.diff"
            src_patch_file = td / "ground_truth.diff"
            test_patch_file.write_text(test_diff, encoding="utf-8")
            src_patch_file.write_text(src_diff, encoding="utf-8")
            with WorktreeSandbox(self.repo_path, base_sha, isolation="none") as sb:
                if not sb.apply_patch(test_patch_file):
                    return None, "verify_patch_failed", [
                        f"slice `{validated['slice_id']}`: test_patch failed to apply: {sb.last_patch_error}"
                    ]
                rc_base, out_base, to_base = sb.run_command(verify_cmd, timeout_seconds=config.verify_timeout)
                if to_base:
                    return None, "verify_timeout", [
                        f"slice `{validated['slice_id']}`: base test verification timed out"
                    ]
                if rc_base == 0:
                    return None, "verify_base_passed", [
                        f"slice `{validated['slice_id']}`: tests already passed on base without source changes (include the failing assertions and omit the fix)"
                    ]
                if not sb.apply_patch(src_patch_file):
                    return None, "verify_patch_failed", [
                        f"slice `{validated['slice_id']}`: source patch failed to apply: {sb.last_patch_error}"
                    ]
                rc_oracle, out_oracle, to_oracle = sb.run_command(verify_cmd, timeout_seconds=config.verify_timeout)
                if to_oracle:
                    return None, "verify_timeout", [
                        f"slice `{validated['slice_id']}`: oracle test verification timed out"
                    ]
                if rc_oracle != 0:
                    tail = "\n".join((out_oracle or out_base or "").splitlines()[-12:])
                    return None, "verify_oracle_failed", [
                        f"slice `{validated['slice_id']}`: oracle tests failed (exit {rc_oracle}): {tail}"
                    ]

        # Gate 4: Anti-leakage + 6-section + contract coverage prompt check
        _sigs, symbol_names = extract_public_contracts_from_diff(src_diff, test_diff)
        required_flags = _extract_test_cli_flags(test_diff)
        required_literals = _extract_test_contract_literals(test_diff, src_diff)
        gate = verify_synthesized_prompt(
            validated["prompt_md"],
            test_diff=test_diff,
            gt_diff=src_diff,
            baseline_prompt=commit_subject,
            required_symbols=symbol_names,
            required_flags=required_flags,
            required_literals=required_literals,
        )
        if not gate.passed:
            return None, "prompt_gate_failed", list(_format_retry_feedback(gate))

        cat = validated["category"] or _classify_category(commit_subject, "", src_files, file_statuses)
        return (
            VerifiedSlice(
                slice_id=validated["slice_id"],
                title=validated["title"],
                category=cat,
                difficulty=difficulty,
                effort_score=effort_score,
                effective_src_lines=effective_src_lines,
                recommended_timeout_seconds=rec_timeout,
                src_files=tuple(src_files),
                test_code_files=tuple(test_code_files),
                src_lines=src_lines,
                hunk_count=hunk_count,
                test_added_lines=test_added_lines,
                src_diff=src_diff,
                test_diff=test_diff,
                prompt_md=validated["prompt_md"],
                parent_sha=commit_sha,
                parent_parent_sha=base_sha,
                test_cmd=tuple(verify_cmd),
                slicer_model=f"{config.tool}:{config.model}",
            ),
            None,
            [],
        )

    def slice_commit(
        self,
        commit_sha: str,
        output_dir: Path | None,
        config: SliceConfig | None = None,
    ) -> SliceSummary:
        """Index commit hunks, invoke isolated CLI slicer with bounded retry, verify all slices, and optionally write tasks."""
        cfg = config if config is not None else SliceConfig()
        validate_slice_config(cfg, self.repo_path)
        git_env = _clean_git_env()

        resolved_sha, base_sha, subject, body = self._resolve_commit_details(commit_sha, git_env)
        src_hunks, test_hunks, ctx = self._load_commit_context(resolved_sha, base_sha, git_env)
        summary = SliceSummary(parent_commit=resolved_sha)

        if cfg.dry_run:
            return summary

        src_lookup = {h.hunk_id: h for h in src_hunks}
        test_lookup = {h.hunk_id: h for h in test_hunks}
        adapter = create_adapter(
            MatrixEntry(
                tool=cfg.tool,
                model=cfg.model,
                command_template=cfg.command_template,
                env=dict(cfg.env),
            )
        )

        retry_feedback: list[str] = []
        verified_slices: list[VerifiedSlice] = []
        for _attempt in range(1, cfg.max_attempts + 1):
            prompt = _build_slicer_prompt(
                commit_subject=subject,
                commit_body=body,
                src_hunks=src_hunks,
                test_hunks=test_hunks,
                config=cfg,
                retry_feedback=retry_feedback,
            )
            with IsolatedGlobalAgentEnv() as iso_env, tempfile.TemporaryDirectory(prefix="swe_slicer_cwd_") as cwd_dir:
                extra_env = iso_env.build_env(cfg.env, tool=cfg.tool)
                exec_res = adapter.execute(
                    worktree_path=Path(cwd_dir),
                    prompt=prompt,
                    model=cfg.model,
                    timeout_seconds=cfg.timeout_seconds,
                    extra_env=extra_env,
                    stream_progress=False,
                    concurrent_mode=False,
                    isolate_global_config=True,
                    sandbox_isolation="full",
                    mcp_config_path=iso_env.empty_mcp_config_path,
                )

            exit_code = int(exec_res.get("tool_exit_code", 1))
            timed_out = bool(exec_res.get("timed_out", False))
            if timed_out:
                summary.rejected_reasons["slicer_timeout"] = summary.rejected_reasons.get("slicer_timeout", 0) + 1
                summary.warnings.append(f"Slicer timed out after {cfg.timeout_seconds}s on {resolved_sha[:7]}.")
                retry_feedback = ["Previous attempt timed out; emit concise JSON immediately."]
                continue
            if exit_code != 0:
                reason = "cli_missing" if exit_code == 127 else "slicer_nonzero_exit"
                summary.rejected_reasons[reason] = summary.rejected_reasons.get(reason, 0) + 1
                summary.warnings.append(
                    f"Slicer CLI exited with code {exit_code} on {resolved_sha[:7]}."
                )
                break

            plan_obj = _extract_slice_plan_json(
                str(exec_res.get("stdout", "")),
                transcript_path=exec_res.get("transcript_path"),
            )
            if (
                not isinstance(plan_obj, dict)
                or set(plan_obj.keys()) != {"slices"}
                or not isinstance(plan_obj.get("slices"), list)
                or not plan_obj["slices"]
            ):
                summary.rejected_reasons["invalid_json"] = summary.rejected_reasons.get("invalid_json", 0) + 1
                retry_feedback = [
                    "Previous output did not contain valid CommitSlicePlan JSON with strictly key 'slices' and a non-empty list."
                ]
                continue

            seen_ids: set[str] = set()
            attempt_feedback: list[str] = []
            attempt_verified: list[VerifiedSlice] = []
            for raw_sl in plan_obj["slices"][: cfg.max_slices_per_commit]:
                validated, err_schema = _validate_slice_entry(
                    raw_sl,
                    src_lookup=src_lookup,
                    test_lookup=test_lookup,
                    allowed_paths=ctx["allowed_paths"],
                    max_slices_seen=seen_ids,
                )
                if err_schema is not None or validated is None:
                    reason = err_schema or "invalid_schema"
                    summary.rejected_reasons[reason] = summary.rejected_reasons.get(reason, 0) + 1
                    attempt_feedback.append(f"Schema/path rejection: {reason}")
                    continue

                verified, err_verify, fb_lines = self._verify_slice_candidate(
                    validated=validated,
                    commit_sha=resolved_sha,
                    base_sha=base_sha,
                    commit_subject=subject,
                    ctx=ctx,
                    config=cfg,
                    git_env=git_env,
                )
                if verified is not None:
                    attempt_verified.append(verified)
                else:
                    reason = err_verify or "verify_failed"
                    summary.rejected_reasons[reason] = summary.rejected_reasons.get(reason, 0) + 1
                    attempt_feedback.extend(fb_lines)

            if attempt_verified:
                verified_slices = attempt_verified
                break
            retry_feedback = attempt_feedback

        summary.slices = verified_slices
        if output_dir is not None and verified_slices:
            write_verified_slices(output_dir, verified_slices, overwrite=cfg.overwrite)
        return summary
