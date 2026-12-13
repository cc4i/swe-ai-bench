"""Opt-in filesystem-isolated prompt synthesizer and anti-leakage verification gate."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import tempfile
from typing import Any

from swe_ai_bench.adapters import (
    _resolve_transcript_file,
    create_adapter,
    resolve_brain_dirs,
)
from swe_ai_bench.miner import (
    _EXPECTED_INTERFACE_CAP,
    _IDENT_RE,
    _NON_PY_DECL_PATTERNS,
    _VERSION_LITERAL_RE,
    _cli_flag_mentioned,
    _extract_files_from_diff,
    _extract_test_cli_flags,
    _extract_test_contract_literals,
    _format_concise_doc,
    _truncate_signature_header,
    classify_changed_path,
)
from swe_ai_bench.models import MatrixEntry
from swe_ai_bench.report import _atomic_write_text
from swe_ai_bench.telemetry import _is_safe_conversation_id

DEFAULT_REFINE_TOOL: str = "antigravity"
DEFAULT_REFINE_MODEL: str = "gemini-4-neon-high"

REQUIRED_PROMPT_SECTIONS: tuple[str, ...] = (
    "## Problem Context",
    "## Requirements",
    "## Public API & CLI Contracts",
    "## Edge Cases",
    "## Acceptance Criteria",
    "## Target Scope",
)

_CODE_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|[0-9]+|[{}()\[\];:=<>!+\-*/.,&|]+")
_IDENT_FULL_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_OP_DELIM_CHAR_RE = re.compile(r"[{}()\[\];:=<>!+\-*/&|]")
_CAMEL_OR_SNAKE_RE = re.compile(r"[A-Z]|_")
_DUNDER_RE = re.compile(r"^__.*__$")
_PY_ALL_CAPS_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,}$")
_PY_ENUM_BASES: frozenset[str] = frozenset({"Enum", "IntEnum", "StrEnum", "Flag", "IntFlag", "ReprEnum"})

_EXT_TO_LANG: dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".go": "go",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".rs": "rust",
    ".java": "java",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".cs": "csharp",
}

_DIFF_GIT_PATH_RE = re.compile(r'^diff --git\s+(?:"a/([^"]+)"|a/(\S+))\s+(?:"b/([^"]+)"|b/(\S+))')
_GO_TYPE_CONST_PREFIX = "^(?:type|const|var)"
_GO_GROUP_BLOCK_RE = re.compile(r"^(const|var)\s*\(")
_GO_STRUCT_BLOCK_RE = re.compile(r"^type\s+([A-Z]\w*)(?:\[[^\]]*\])?\s+struct\s*\{")
_TS_OBJ_BLOCK_RE = re.compile(
    r"^export\s+(?:default\s+)?(?:interface|type)\s+([A-Za-z_]\w*)(?:<[^>]*>)?(?:\s+extends\s+[^{]+)?\s*(?:=\s*)?\{"
)
_RUST_STRUCT_BLOCK_RE = re.compile(
    r"^pub(?:\([^)]+\))?\s+struct\s+([A-Za-z_]\w*)(?:<[^>]*>)?\s*(?:where\s+[^{]+)?\{"
)
_GO_BLOCK_CONST_RE = re.compile(r"^(?P<name>[A-Z]\w*)(?:\s+.+)?$")
_GO_BLOCK_PRIV_CONST_RE = re.compile(r"^(?P<name>[a-z][A-Za-z0-9_]*)\b")
_GO_STRUCT_FIELD_RE = re.compile(r"^(?P<name>[A-Z]\w*)\s+(?P<rest>.+)$")
_TS_PROP_RE = re.compile(r"^(?:readonly\s+)?(?P<name>[A-Za-z_]\w*)\??\s*:\s*(?P<type>.+)$")
_RUST_FIELD_RE = re.compile(r"^pub(?:\([^)]+\))?\s+(?P<name>[A-Za-z_]\w*)\s*:\s*(?P<type>.+)$")

_PY_DEF_RE = re.compile(r"^(?P<async>async\s+)?def\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*\(")
_PY_CLASS_RE = re.compile(r"^class\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?:\((?P<bases>[^)]*)\))?\s*:")
_PY_ANN_FIELD_RE = re.compile(r"^(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*:\s*(?P<ann>[^=]+?)(?:\s*=.*)?$")
_PY_ASSIGN_RE = re.compile(r"^(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*=(?!=)")

_PY_PRIV_DEF_RE = re.compile(r"^\s*(?:async\s+)?def\s+(?P<name>_[A-Za-z0-9_]+)\s*\(")
_PY_PRIV_CLASS_RE = re.compile(r"^\s*class\s+(?P<name>_[A-Za-z0-9_]+)\b")
_PY_PRIV_CONST_RE = re.compile(r"^(?P<name>_[A-Za-z0-9_]+)\s*(?::[^=]+)?=(?!=)")

_GO_PRIV_FUNC_RE = re.compile(
    r"^func\s+(?:\([^)]+\)\s*)?(?P<name>[a-z][A-Za-z0-9_]*)\s*(?:\[[^\]]*\])?\s*\("
)
_GO_PRIV_DECL_RE = re.compile(r"^(?:type|const|var)\s+(?P<name>[a-z][A-Za-z0-9_]*)\b")
_TS_PRIV_TOP_RE = re.compile(
    r"^(?:async\s+)?(?:function|class|const|let|var|type|interface|enum)\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\b"
)
_TS_PRIV_MEMBER_RE = re.compile(
    r"^\s+(?:private\s+(?:static\s+)?(?:readonly\s+)?(?:async\s+)?(?P<name>[A-Za-z_][A-Za-z0-9_]*)\b|"
    r"#(?P<hash_name>[A-Za-z_][A-Za-z0-9_]*)\s*[(=:])"
)
_RUST_PRIV_TOP_RE = re.compile(
    r"^(?:async\s+)?(?:unsafe\s+)?(?:const\s+)?(?:fn|struct|enum|trait|type|const|static)\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\b"
)
_RUST_PRIV_FN_RE = re.compile(
    r"^\s+(?:async\s+)?(?:unsafe\s+)?(?:const\s+)?fn\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*[<(]"
)
_JAVA_PRIV_DECL_RE = re.compile(
    r"^\s*private\s+(?:static\s+)?(?:(?:final|readonly|const|suspend|async|override|inline)\s+)*"
    r"(?:(?:class|interface|enum|record|struct|fun|val|var)\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)|"
    r"[\w<>\[\], ?]+\s+(?P<mname>[A-Za-z_][A-Za-z0-9_]*)\s*[(=;])"
)

_IMPORT_LINE_RE = re.compile(
    r"^(?:import\b|from\s+\S+\s+import\b|package\s+\w+|use\s+\S+|using\s+\S+|#include\b|export\s+.*\bfrom\s+['\"])"
)
_TOP_DECL_LINE_RE = re.compile(
    r"^(?:(?:async\s+)?def\s+|class\s+|@|func\s+|type\s+|const\s+|var\s+|export\s+|pub(?:\([^)]+\))?\s+|"
    r"public\s+|private\s+|protected\s+|interface\s+|struct\s+|enum\s+|trait\s+|impl\s+|"
    r"(?:async\s+)?function\s+|abstract\s+class\s+|(?:async\s+)?(?:unsafe\s+)?fn\s+)"
)
_INDENTED_DECL_LINE_RE = re.compile(
    r"^(?:(?:async\s+)?def\s+|class\s+|@|func\s+|(?:pub(?:\([^)]+\))?\s+)?(?:async\s+)?fn\s+|"
    r"(?:public|private|protected)\s+)"
)
_PY_TRIPLE_QUOTE_START_RE = re.compile(r'^(?:[rRuUfFbB]{0,2})("""|\'\'\')')
_DECL_BLOCK_PAREN_START_RE = re.compile(r"^(?:const|var|import|type)\s*\(")
_DECL_BLOCK_BRACE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^type\s+[A-Za-z_]\w*(?:\[[^\]]*\])?\s+(?:struct|interface)\s*\{"),
    re.compile(r"^(?:export\s+(?:default\s+)?)?(?:interface|enum)\s+[A-Za-z_]\w*.*\{"),
    re.compile(r"^(?:export\s+(?:default\s+)?)?type\s+[A-Za-z_]\w*(?:<[^>]*>)?\s*=\s*\{"),
    re.compile(r"^(?:pub(?:\([^)]+\))?\s+)?(?:struct|enum)\s+[A-Za-z_]\w*.*\{"),
    re.compile(r"^(?:(?:public|private|protected)\s+)?(?:interface|enum)\s+[A-Za-z_]\w*.*\{"),
)

_GENERIC_TEST_FILE_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:"
    r"test_[A-Za-z0-9_]+\.(?:py|c|cc|cpp)"
    r"|[A-Za-z0-9_]+_test\.(?:py|go|rs|rb|cc|cpp|cxx)"
    r"|[A-Za-z0-9_]+_unittest\.(?:cc|cpp)"
    r"|[A-Za-z0-9_.-]+\.(?:test|spec)\.(?:ts|tsx|js|jsx|mjs|cjs)"
    r"|[A-Za-z0-9_]+(?:Test|Tests|IT)\.(?:java|kt|cs|php)"
    r"|[A-Za-z0-9_]+_spec\.rb"
    r"|conftest\.py"
    r")(?![A-Za-z0-9_.-])"
)

_TEST_SYMBOL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bfunc\s+(?P<name>(?:Test|Benchmark|Fuzz|Example)[A-Za-z0-9_]*)\s*\("),
    re.compile(r"\b(?:async\s+)?def\s+(?P<name>test_[A-Za-z0-9_]+)\s*\("),
    re.compile(r"\bclass\s+(?P<name>Test[A-Za-z0-9_]+)\b"),
    re.compile(r"\bfn\s+(?P<name>test_[A-Za-z0-9_]+)\s*\("),
    re.compile(r"\b(?:void|fun)\s+(?P<name>test[A-Z][A-Za-z0-9_]*)\s*\("),
)
_RUST_TEST_ATTR_RE = re.compile(r"^\s*#\[(?:\w+::)*test\b")
_RUST_FN_NAME_RE = re.compile(r"\bfn\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*\(")

_LOCAL_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?<![A-Za-z0-9_.-])/(?:Users|home)/[^\s`\"'<>)\]]+"),
    re.compile(r"(?i)(?<![A-Za-z0-9_.-])[A-Z]:[/\\]Users[/\\][^\s`\"'<>)\]]+"),
    re.compile(r"(?<![A-Za-z0-9_.-])\.git(?:/[^\s`\"'<>)\]]*)?(?![A-Za-z0-9_.-])"),
)

_FENCE_OPEN_RE = re.compile(r"^(`{3,})\s*(.*?)\s*$")
_FENCE_CLOSE_RE = re.compile(r"^(`{3,})\s*$")
_H1_HEADING_RE = re.compile(r"^#\s+\S")
_H2_HEADING_RE = re.compile(r"^##\s+\S")

_PROMPT_MIN_LEN = 200
_PROMPT_MAX_LEN = 24000
_SECTION_MIN_NON_WS = 10
_TEST_DIFF_PROMPT_CAP = 40000

_JSON_TEXT_PRIORITY_KEYS: tuple[str, ...] = (
    "result",
    "response",
    "content",
    "text",
    "output",
    "message",
)
_SKIP_BLOCK_TYPES: frozenset[str] = frozenset({"thinking", "reasoning", "redacted_thinking"})
_SKIP_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "reasoning",
        "thinking",
        "redacted_thinking",
        "user_input",
        "user",
        "system",
        "thread.started",
        "turn.started",
        "turn.completed",
        "tool_use",
        "tool_result",
        "error",
    }
)
_SKIP_ITEM_TYPES: frozenset[str] = frozenset(
    {
        "reasoning",
        "thinking",
        "redacted_thinking",
        "command_execution",
        "tool_call",
        "function_call",
        "file_change",
        "mcp_tool_call",
    }
)
_PREFERRED_ITEM_TYPES: frozenset[str] = frozenset(
    {"agent_message", "assistant_message", "message", "text", "output_text"}
)
_PREFERRED_EVENT_TYPES: frozenset[str] = frozenset(
    {"planner_response", "agent_message", "assistant", "assistant_message", "result", "final"}
)


@dataclass(frozen=True)
class RefineConfig:
    """Configuration controlling isolated prompt refinement."""

    tool: str = DEFAULT_REFINE_TOOL
    model: str = DEFAULT_REFINE_MODEL
    command_template: str | None = None
    argv: tuple[str, ...] | None = None
    only_needs_review: bool = False
    task_ids: tuple[str, ...] = ()
    timeout_seconds: int = 180
    max_retries: int = 1
    dry_run: bool = False
    fail_on_error: bool = False
    env: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class GateResult:
    """Structured result from verify_synthesized_prompt()."""

    passed: bool
    leakage_violations: tuple[str, ...] = ()
    structure_violations: tuple[str, ...] = ()
    coverage_violations: tuple[str, ...] = ()

    @property
    def all_violations(self) -> tuple[str, ...]:
        return (
            *self.leakage_violations,
            *self.structure_violations,
            *self.coverage_violations,
        )


@dataclass(frozen=True)
class TaskRefineResult:
    """Per-task refinement outcome."""

    task_id: str
    status: str
    attempts: int
    prompt_quality: str
    violations: tuple[str, ...] = ()
    error: str | None = None


@dataclass
class RefineSummary:
    """Aggregate summary returned by TaskPromptRefiner.refine_tasks()."""

    tasks_dir: Path
    tool: str
    model: str
    results: list[TaskRefineResult] = field(default_factory=list)

    @property
    def refined_count(self) -> int:
        return sum(1 for r in self.results if r.status == "refined")

    @property
    def skipped_count(self) -> int:
        return sum(1 for r in self.results if r.status == "skipped")

    @property
    def failed_count(self) -> int:
        return sum(1 for r in self.results if r.status == "failed")

    @property
    def attempted_count(self) -> int:
        return sum(1 for r in self.results if r.status in ("refined", "failed"))


def validate_refine_options(config: RefineConfig) -> None:
    """Validate RefineConfig scalar bounds, model rules, and adapter availability."""
    if isinstance(config.timeout_seconds, bool) or not isinstance(config.timeout_seconds, int):
        raise ValueError("--timeout must be an integer between 1 and 86400.")
    if config.timeout_seconds < 1 or config.timeout_seconds > 86400:
        raise ValueError(
            f"--timeout must be between 1 and 86400 seconds (got {config.timeout_seconds})."
        )

    if isinstance(config.max_retries, bool) or not isinstance(config.max_retries, int):
        raise ValueError("--max-retries must be an integer between 0 and 3.")
    if config.max_retries < 0 or config.max_retries > 3:
        raise ValueError(
            f"--max-retries must be between 0 and 3 (got {config.max_retries})."
        )

    if config.command_template is not None and config.argv is not None:
        raise ValueError("Provide at most one of --command-template or --argv, not both.")
    if config.command_template is not None and not config.command_template.strip():
        raise ValueError("--command-template must be non-empty.")
    if config.argv is not None and (
        len(config.argv) == 0 or any(not isinstance(tok, str) or not tok.strip() for tok in config.argv)
    ):
        raise ValueError("--argv must contain non-empty argument tokens.")

    model_clean = config.model.strip()
    if "\x00" in model_clean or "\n" in model_clean or "\r" in model_clean:
        raise ValueError("Invalid --model value: control characters are not allowed.")
    if not config.dry_run:
        if not model_clean or len(model_clean) > 128:
            raise ValueError("--model is required (1..128 chars) unless --dry-run is set.")
    elif len(model_clean) > 128:
        raise ValueError("--model must be at most 128 characters.")

    # Always validate adapter construction even under --dry-run so invalid tool/templates exit 2.
    create_adapter(
        MatrixEntry(
            tool=config.tool,
            model=model_clean or "dry-run",
            command_template=config.command_template,
            argv=config.argv,
            env=dict(config.env),
        )
    )


def validate_refine_config(config: RefineConfig, tasks_dir: Path) -> list[Path]:
    """Validate RefineConfig bounds, adapter setup, and target task directories."""
    if not tasks_dir.exists():
        raise FileNotFoundError(f"Tasks directory not found: {tasks_dir}")
    if not tasks_dir.is_dir():
        raise ValueError(f"Tasks path is not a directory: {tasks_dir}")

    validate_refine_options(config)

    resolved_root = tasks_dir.resolve()
    if config.task_ids:
        selected: dict[str, Path] = {}
        for raw_tid in config.task_ids:
            if not isinstance(raw_tid, str):
                raise ValueError(f"Invalid --task-id: {raw_tid!r}")
            tid = raw_tid.strip()
            if (
                not tid
                or tid != raw_tid
                or tid in (".", "..")
                or "/" in tid
                or "\\" in tid
                or ".." in tid
                or "\x00" in tid
                or Path(tid).name != tid
            ):
                raise ValueError(f"Unsafe or invalid --task-id: {raw_tid!r}")
            cand = tasks_dir / tid
            resolved_cand = cand.resolve()
            try:
                resolved_cand.relative_to(resolved_root)
            except ValueError as exc:
                raise ValueError(f"--task-id resolves outside tasks_dir: {raw_tid!r}") from exc
            if resolved_cand == resolved_root:
                raise ValueError(f"Unsafe or invalid --task-id: {raw_tid!r}")
            if not cand.is_dir() or not (cand / "prompt.md").is_file():
                raise ValueError(
                    f"Task directory not found or missing prompt.md for --task-id {tid!r}."
                )
            selected[tid] = cand
        return [selected[k] for k in sorted(selected)]

    discovered: list[Path] = []
    for entry in sorted(tasks_dir.iterdir(), key=lambda p: p.name):
        if not entry.is_dir() or not (entry / "prompt.md").is_file():
            continue
        try:
            resolved_entry = entry.resolve()
            resolved_entry.relative_to(resolved_root)
        except (OSError, ValueError):
            continue
        if resolved_entry == resolved_root:
            continue
        discovered.append(entry)
    return discovered


def _lang_for_file(file_path: str | None) -> str | None:
    if not file_path:
        return None
    return _EXT_TO_LANG.get(Path(file_path).suffix.lower())


def _unquote_header_path(raw: str) -> str:
    val = raw.strip()
    if "\t" in val:
        val = val.split("\t", 1)[0].strip()
    if len(val) >= 2 and val.startswith('"') and val.endswith('"'):
        val = val[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return val


def _extract_section_path(lines: list[str]) -> str | None:
    files = _extract_files_from_diff("\n".join(lines))
    if files:
        return files[0]
    old_p: str | None = None
    new_p: str | None = None
    for ln in lines:
        if ln.startswith("@@ "):
            break
        if ln.startswith("diff --git "):
            m = _DIFF_GIT_PATH_RE.match(ln)
            if m:
                new_p = m.group(3) or m.group(4) or new_p
                old_p = m.group(1) or m.group(2) or old_p
        elif ln.startswith("--- "):
            raw = _unquote_header_path(ln[4:])
            if raw != "/dev/null":
                old_p = raw[2:] if raw.startswith("a/") else raw
        elif ln.startswith("+++ "):
            raw = _unquote_header_path(ln[4:])
            if raw != "/dev/null":
                new_p = raw[2:] if raw.startswith("b/") else raw
    return new_p or old_p


def _split_diff_sections(diff_text: str) -> list[tuple[str | None, list[str]]]:
    """Split a unified diff into (file_path_or_none, lines) sections."""
    if not diff_text or not diff_text.strip():
        return []
    lines = diff_text.splitlines()
    has_diff_git = any(ln.startswith("diff --git ") for ln in lines)
    sections: list[list[str]] = []
    if has_diff_git:
        cur: list[str] = []
        for ln in lines:
            if ln.startswith("diff --git "):
                if cur:
                    sections.append(cur)
                cur = [ln]
            elif cur:
                cur.append(ln)
        if cur:
            sections.append(cur)
        return [(_extract_section_path(sec), sec) for sec in sections]

    has_file_headers = any(ln.startswith(("--- ", "+++ ")) for ln in lines)
    if has_file_headers:
        cur = []
        for ln in lines:
            if ln.startswith("--- ") and cur and any(x.startswith("+++ ") for x in cur):
                sections.append(cur)
                cur = [ln]
            else:
                cur.append(ln)
        if cur:
            sections.append(cur)
        return [(_extract_section_path(sec), sec) for sec in sections]

    return [(None, lines)]


def filter_test_code_diff(test_diff: str) -> str:
    """Keep only unified-diff sections whose target file classifies as 'test_code'."""
    sections = _split_diff_sections(test_diff)
    if not sections:
        return ""
    kept: list[str] = []
    for path, sec_lines in sections:
        if path is None or classify_changed_path(path) == "test_code":
            kept.append("\n".join(sec_lines))
    if not kept:
        return ""
    return "\n".join(kept) + ("\n" if test_diff.endswith("\n") else "")


def _strip_inline_comment(line: str) -> str:
    in_quote: str | None = None
    escaped = False
    n = len(line)
    for i, ch in enumerate(line):
        if in_quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'", "`"):
            in_quote = ch
            continue
        if ch == "/" and i + 1 < n and line[i + 1] == "/":
            return line[:i].rstrip()
    return line


def _paren_balance(text: str) -> int:
    depth = 0
    in_quote: str | None = None
    escaped = False
    for ch in text:
        if in_quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'", "`"):
            in_quote = ch
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
    return depth


def _strip_py_header_colon(sig: str) -> str:
    depth = 0
    in_quote: str | None = None
    escaped = False
    for i, ch in enumerate(sig):
        if in_quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
            continue
        if ch in ("(", "[", "{"):
            depth += 1
        elif ch in (")", "]", "}") and depth > 0:
            depth -= 1
        elif ch == ":" and depth == 0:
            return sig[:i].strip()
    return sig.rstrip(":").strip()


def _peek_py_docstring(lines: list[str], start_idx: int, parent_indent: int) -> str:
    """Extract concise single-sentence docstring from added Python lines immediately following a def/class."""
    idx = start_idx
    n = len(lines)
    while idx < n:
        ln = lines[idx]
        if ln.startswith("-") and not ln.startswith("---"):
            idx += 1
            continue
        if ln.startswith("@@ ") or ln.startswith("diff --git "):
            return ""
        if not (ln.startswith("+") and not ln.startswith("+++")):
            return ""
        raw = ln[1:]
        stripped = raw.strip()
        if not stripped:
            idx += 1
            continue
        indent = len(raw) - len(raw.lstrip(" \t"))
        if indent <= parent_indent:
            return ""
        for quote in ('"""', "'''"):
            if stripped.startswith(quote):
                rest = stripped[3:]
                if quote in rest:
                    inner = rest.split(quote, 1)[0]
                    return _format_concise_doc(inner)
                parts = [rest]
                j = idx + 1
                while j < n and j < idx + 12:
                    nxt = lines[j]
                    if not (nxt.startswith("+") and not nxt.startswith("+++")):
                        break
                    nxt_s = nxt[1:].strip()
                    if quote in nxt_s:
                        parts.append(nxt_s.split(quote, 1)[0])
                        break
                    parts.append(nxt_s)
                    j += 1
                return _format_concise_doc("\n".join(parts))
        return ""
    return ""


def _extract_py_contracts_from_section(
    sec_lines: list[str],
    test_idents: set[str],
    add_entry: Any,
) -> None:
    in_hunk = False
    cur_class: str | None = None
    cur_class_is_enum = False
    cur_class_indent = 0
    in_method_body = False
    method_indent = 0
    i = 0
    n = len(sec_lines)
    while i < n:
        ln = sec_lines[i]
        if ln.startswith("@@ "):
            in_hunk = True
            cur_class = None
            cur_class_is_enum = False
            in_method_body = False
            i += 1
            continue
        if not in_hunk:
            if ln.startswith(("diff --git ", "--- ", "+++ ", "index ")):
                i += 1
                continue
            # Support headerless snippet lines
            in_hunk = True

        if ln.startswith("-") and not ln.startswith("---"):
            i += 1
            continue

        is_added = ln.startswith("+") and not ln.startswith("+++")
        is_context = ln.startswith(" ")
        if not (is_added or is_context):
            i += 1
            continue

        raw = ln[1:]
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        indent = len(raw) - len(raw.lstrip(" \t"))

        if indent == 0:
            in_method_body = False
            m_cls = _PY_CLASS_RE.match(stripped)
            if m_cls:
                cls_name = m_cls.group("name")
                bases_raw = (m_cls.group("bases") or "").strip()
                if cls_name.startswith("_"):
                    cur_class = None
                    cur_class_is_enum = False
                else:
                    cur_class = cls_name
                    cur_class_indent = 0
                    base_tokens = {b.strip().split(".")[-1] for b in bases_raw.split(",") if b.strip()}
                    cur_class_is_enum = bool(base_tokens & _PY_ENUM_BASES)
                    if is_added and cls_name in test_idents:
                        sig = f"class {cls_name}({bases_raw})" if bases_raw else f"class {cls_name}"
                        doc = _peek_py_docstring(sec_lines, i + 1, indent)
                        add_entry(cls_name, sig, doc)
                i += 1
                continue

            if not stripped.startswith("@"):
                cur_class = None
                cur_class_is_enum = False

            if is_added:
                m_def = _PY_DEF_RE.match(stripped)
                if m_def:
                    sym = m_def.group("name")
                    header_parts = [stripped]
                    bal = _paren_balance(stripped)
                    j = i
                    while (bal > 0 or ":" not in header_parts[-1]) and j + 1 < n and j - i < 10:
                        nxt = sec_lines[j + 1]
                        if not (nxt.startswith("+") and not nxt.startswith("+++")):
                            break
                        nxt_s = nxt[1:].strip()
                        header_parts.append(nxt_s)
                        bal += _paren_balance(nxt_s)
                        j += 1
                    full_header = " ".join(header_parts)
                    if not sym.startswith("_") and sym in test_idents:
                        sig = _strip_py_header_colon(full_header)
                        doc = _peek_py_docstring(sec_lines, j + 1, indent)
                        add_entry(sym, sig, doc)
                    i = j + 1
                    continue

                m_ann = _PY_ANN_FIELD_RE.match(stripped)
                if m_ann and _PY_ALL_CAPS_RE.match(m_ann.group("name")):
                    sym = m_ann.group("name")
                    if sym in test_idents:
                        ann = m_ann.group("ann").strip()
                        add_entry(sym, f"{sym}: {ann}", "")
                    i += 1
                    continue

                m_asg = _PY_ASSIGN_RE.match(stripped)
                if m_asg and _PY_ALL_CAPS_RE.match(m_asg.group("name")):
                    sym = m_asg.group("name")
                    if sym in test_idents:
                        add_entry(sym, sym, "")
                    i += 1
                    continue
            i += 1
            continue

        # Indented lines inside a public class
        if cur_class is not None and indent > cur_class_indent:
            if in_method_body and indent > method_indent:
                i += 1
                continue
            in_method_body = False
            m_mdef = _PY_DEF_RE.match(stripped)
            if m_mdef:
                in_method_body = True
                method_indent = indent
                sym = m_mdef.group("name")
                header_parts = [stripped]
                bal = _paren_balance(stripped)
                j = i
                while (bal > 0 or ":" not in header_parts[-1]) and j + 1 < n and j - i < 10:
                    nxt = sec_lines[j + 1]
                    if not (nxt.startswith("+") and not nxt.startswith("+++")):
                        break
                    nxt_s = nxt[1:].strip()
                    header_parts.append(nxt_s)
                    bal += _paren_balance(nxt_s)
                    j += 1
                if is_added and not sym.startswith("_") and sym in test_idents:
                    sig = f"class {cur_class}: {_strip_py_header_colon(' '.join(header_parts))}"
                    doc = _peek_py_docstring(sec_lines, j + 1, indent)
                    add_entry(sym, sig, doc)
                i = j + 1
                continue

            if is_added:
                m_fann = _PY_ANN_FIELD_RE.match(stripped)
                if m_fann and not m_fann.group("name").startswith("_"):
                    sym = m_fann.group("name")
                    if sym in test_idents:
                        ann = m_fann.group("ann").strip()
                        add_entry(sym, f"class {cur_class}: {sym}: {ann}", "")
                    i += 1
                    continue
                if cur_class_is_enum:
                    m_em = _PY_ASSIGN_RE.match(stripped)
                    if m_em and not m_em.group("name").startswith("_"):
                        sym = m_em.group("name")
                        if sym in test_idents:
                            add_entry(sym, f"class {cur_class}: {sym}", "")
                        i += 1
                        continue
        i += 1


def _extract_non_py_contracts_from_section(
    sec_lines: list[str],
    lang: str | None,
    test_idents: set[str],
    add_entry: Any,
) -> None:
    in_hunk = False
    comment_buf: list[str] = []
    block_kind: str | None = None
    block_name = ""
    i = 0
    n = len(sec_lines)
    while i < n:
        ln = sec_lines[i]
        if ln.startswith("@@ "):
            in_hunk = True
            comment_buf = []
            block_kind = None
            block_name = ""
            i += 1
            continue
        if not in_hunk:
            if ln.startswith(("diff --git ", "--- ", "+++ ", "index ")):
                i += 1
                continue
            in_hunk = True

        if ln.startswith("-") and not ln.startswith("---"):
            i += 1
            continue

        is_added = ln.startswith("+") and not ln.startswith("+++")
        is_context = ln.startswith(" ")
        if not (is_added or is_context):
            i += 1
            continue

        raw = ln[1:]
        stripped = raw.strip()
        if not stripped:
            comment_buf = []
            i += 1
            continue

        if stripped.startswith(("//", "///", "/*", "*", "*/")):
            comment_buf.append(stripped)
            i += 1
            continue
        if lang == "rust" and stripped.startswith("#["):
            i += 1
            continue
        if lang in ("java", "kotlin", "csharp") and stripped.startswith("@"):
            i += 1
            continue

        is_unindented = raw == raw.lstrip(" \t")
        cleaned = _strip_inline_comment(stripped).strip()

        # Detect closing of tracked top-level Go/TS/Rust blocks
        if block_kind in ("const", "var") and cleaned.startswith(")"):
            block_kind = None
            block_name = ""
            comment_buf = []
            i += 1
            continue
        if block_kind in ("struct", "interface", "rust_struct") and is_unindented and cleaned.startswith("}"):
            block_kind = None
            block_name = ""
            comment_buf = []
            i += 1
            continue

        # Detect opening of tracked Go/TS/Rust container blocks
        opened_block = False
        if is_unindented and block_kind is None:
            if lang in ("go", None):
                m_grp = _GO_GROUP_BLOCK_RE.match(cleaned)
                if m_grp:
                    block_kind = m_grp.group(1)
                    block_name = ""
                    opened_block = True
                else:
                    m_st = _GO_STRUCT_BLOCK_RE.match(cleaned)
                    if m_st:
                        block_kind = "struct"
                        block_name = m_st.group(1)
                        opened_block = True
            if not opened_block and lang in ("typescript", "javascript", None):
                m_ts = _TS_OBJ_BLOCK_RE.match(cleaned)
                if m_ts:
                    block_kind = "interface"
                    block_name = m_ts.group(1)
                    opened_block = True
            if not opened_block and lang in ("rust", None):
                m_rs = _RUST_STRUCT_BLOCK_RE.match(cleaned)
                if m_rs:
                    block_kind = "rust_struct"
                    block_name = m_rs.group(1)
                    opened_block = True

        doc = _format_concise_doc("\n".join(comment_buf))
        comment_buf = []

        if not is_added:
            if opened_block and (
                (block_kind in ("const", "var") and ")" in cleaned)
                or (block_kind in ("struct", "interface", "rust_struct") and cleaned.endswith("}"))
            ):
                block_kind = None
                block_name = ""
            i += 1
            continue

        matched_top = False
        for pat in _NON_PY_DECL_PATTERNS:
            is_go_pat = pat.pattern.startswith(_GO_TYPE_CONST_PREFIX)
            if is_go_pat and lang not in ("go", None):
                continue
            if (is_go_pat or pat.pattern.startswith(r"^func\s+")) and lang == "go" and not is_unindented:
                continue
            m = pat.match(cleaned)
            if not m:
                continue
            matched_top = True
            groups = m.groupdict()
            sym = groups.get("name") or groups.get("type_name") or groups.get("method_name")
            header_parts = [cleaned]
            bal = _paren_balance(cleaned)
            j = i
            while bal > 0 and j + 1 < n and j - i < 10:
                nxt = sec_lines[j + 1]
                if not (nxt.startswith("+") and not nxt.startswith("+++")):
                    break
                nxt_clean = _strip_inline_comment(nxt[1:].strip()).strip()
                header_parts.append(nxt_clean)
                bal += _paren_balance(nxt_clean)
                j += 1
            sig = _truncate_signature_header(" ".join(header_parts))
            if sym and not sym.startswith("_") and sym in test_idents:
                add_entry(sym, sig, doc)
            i = j + 1
            break

        if matched_top:
            if opened_block and cleaned.endswith("}"):
                block_kind = None
                block_name = ""
            continue

        if opened_block:
            if (block_kind in ("const", "var") and ")" in cleaned) or (
                block_kind in ("struct", "interface", "rust_struct") and cleaned.endswith("}")
            ):
                block_kind = None
                block_name = ""
            i += 1
            continue

        if block_kind is not None:
            if block_kind in ("const", "var") and lang in ("go", None):
                header = _truncate_signature_header(cleaned)
                m_const = _GO_BLOCK_CONST_RE.match(header)
                if m_const:
                    sym = m_const.group("name")
                    if sym in test_idents:
                        add_entry(sym, f"{block_kind} {header}", doc)
            elif block_kind == "struct" and lang in ("go", None):
                header = _truncate_signature_header(cleaned)
                m_fld = _GO_STRUCT_FIELD_RE.match(header)
                if m_fld:
                    sym = m_fld.group("name")
                    if sym in test_idents:
                        add_entry(sym, f"type {block_name} struct: {sym} {m_fld.group('rest').strip()}", doc)
            elif block_kind == "interface" and lang in ("typescript", "javascript", None):
                prop_clean = cleaned.rstrip(";,").strip()
                m_prop = _TS_PROP_RE.match(prop_clean)
                if m_prop and not m_prop.group("name").startswith("_"):
                    sym = m_prop.group("name")
                    if sym in test_idents:
                        add_entry(sym, f"interface {block_name}: {prop_clean}", doc)
            elif block_kind == "rust_struct" and lang in ("rust", None):
                fld_clean = cleaned.rstrip(",").strip()
                m_rfld = _RUST_FIELD_RE.match(fld_clean)
                if m_rfld and not m_rfld.group("name").startswith("_"):
                    sym = m_rfld.group("name")
                    if sym in test_idents:
                        add_entry(sym, f"pub struct {block_name}: {fld_clean}", doc)
        i += 1


def extract_public_contracts_from_diff(
    gt_diff: str,
    test_diff: str,
) -> tuple[list[str], list[str]]:
    """Extract exported declaration headers + concise docs from gt_diff cross-referenced with test_code_diff."""
    test_code_diff = filter_test_code_diff(test_diff)
    test_added = [
        ln[1:]
        for ln in test_code_diff.splitlines()
        if ln.startswith("+") and not ln.startswith("+++")
    ]
    test_idents = set(_IDENT_RE.findall("\n".join(test_added)))
    if not test_idents or not gt_diff.strip():
        return [], []

    sigs_with_docs: list[str] = []
    symbol_names: list[str] = []
    seen_sigs: set[str] = set()
    seen_syms: set[str] = set()

    def _add(sym: str, sig: str, doc: str = "") -> None:
        if not sig or not sym or sig in seen_sigs or len(sigs_with_docs) >= _EXPECTED_INTERFACE_CAP:
            return
        seen_sigs.add(sig)
        formatted = f"{sig}: {doc}" if doc else sig
        sigs_with_docs.append(formatted)
        if sym not in seen_syms:
            seen_syms.add(sym)
            symbol_names.append(sym)

    for path, sec_lines in _split_diff_sections(gt_diff):
        if path is not None and classify_changed_path(path) != "source_code":
            continue
        lang = _lang_for_file(path)
        if lang == "python":
            _extract_py_contracts_from_section(sec_lines, test_idents, _add)
        else:
            _extract_non_py_contracts_from_section(sec_lines, lang, test_idents, _add)
        if len(sigs_with_docs) >= _EXPECTED_INTERFACE_CAP:
            break

    return sigs_with_docs, symbol_names


def _is_polyglot_private_shape(sym: str) -> bool:
    return (
        len(sym) >= 5
        and sym not in ("main", "init")
        and _CAMEL_OR_SNAKE_RE.search(sym) is not None
    )


def extract_private_symbols_from_diff(
    gt_diff: str,
    baseline_prompt: str,
    test_diff: str,
) -> set[str]:
    """Extract newly added private/unexported symbols from gt_diff absent from baseline_prompt and test_diff."""
    if not gt_diff.strip():
        return set()

    private_syms: set[str] = set()
    for path, sec_lines in _split_diff_sections(gt_diff):
        if path is not None and classify_changed_path(path) != "source_code":
            continue
        lang = _lang_for_file(path)
        in_go_group = False

        for ln in sec_lines:
            if ln.startswith("@@ "):
                in_go_group = False
                continue
            if ln.startswith(("diff --git ", "--- ", "+++ ", "index ")):
                continue
            is_added = ln.startswith("+") and not ln.startswith("+++")
            is_context = ln.startswith(" ")
            if not (is_added or is_context):
                continue

            raw = ln[1:]
            stripped = raw.strip()
            if not stripped or stripped.startswith(("#", "//", "/*", "*", "*/")):
                continue
            is_unindented = raw == raw.lstrip(" \t")
            cleaned = _strip_inline_comment(stripped).strip()

            if lang in ("go", None):
                if in_go_group and cleaned.startswith(")"):
                    in_go_group = False
                    continue
                if is_unindented and _GO_GROUP_BLOCK_RE.match(cleaned):
                    in_go_group = ")" not in cleaned
                    continue

            if not is_added:
                continue

            if lang == "python":
                for pat in (_PY_PRIV_DEF_RE, _PY_PRIV_CLASS_RE):
                    m = pat.match(raw)
                    if m:
                        sym = m.group("name")
                        if len(sym) >= 4 and not _DUNDER_RE.match(sym):
                            private_syms.add(sym)
                        break
                else:
                    if is_unindented:
                        m_const = _PY_PRIV_CONST_RE.match(raw)
                        if m_const:
                            sym = m_const.group("name")
                            if len(sym) >= 4 and not _DUNDER_RE.match(sym):
                                private_syms.add(sym)
                continue

            if lang == "go":
                if is_unindented:
                    m_fn = _GO_PRIV_FUNC_RE.match(cleaned)
                    if m_fn and _is_polyglot_private_shape(m_fn.group("name")):
                        private_syms.add(m_fn.group("name"))
                        continue
                    m_decl = _GO_PRIV_DECL_RE.match(cleaned)
                    if m_decl and _is_polyglot_private_shape(m_decl.group("name")):
                        private_syms.add(m_decl.group("name"))
                        continue
                elif in_go_group:
                    m_g = _GO_BLOCK_PRIV_CONST_RE.match(cleaned)
                    if m_g and _is_polyglot_private_shape(m_g.group("name")):
                        private_syms.add(m_g.group("name"))
                continue

            if lang in ("typescript", "javascript"):
                if is_unindented and not cleaned.startswith("export "):
                    m_ts = _TS_PRIV_TOP_RE.match(cleaned)
                    if m_ts and _is_polyglot_private_shape(m_ts.group("name")):
                        private_syms.add(m_ts.group("name"))
                        continue
                m_mem = _TS_PRIV_MEMBER_RE.match(raw)
                if m_mem:
                    sym = m_mem.group("name") or m_mem.group("hash_name")
                    if sym and _is_polyglot_private_shape(sym):
                        private_syms.add(sym)
                continue

            if lang == "rust":
                if is_unindented and not cleaned.startswith("pub"):
                    m_rt = _RUST_PRIV_TOP_RE.match(cleaned)
                    if m_rt and _is_polyglot_private_shape(m_rt.group("name")):
                        private_syms.add(m_rt.group("name"))
                        continue
                elif not stripped.startswith("pub"):
                    m_rf = _RUST_PRIV_FN_RE.match(raw)
                    if m_rf and _is_polyglot_private_shape(m_rf.group("name")):
                        private_syms.add(m_rf.group("name"))
                continue

            if lang in ("java", "kotlin", "csharp"):
                m_jv = _JAVA_PRIV_DECL_RE.match(raw)
                if m_jv:
                    sym = m_jv.group("name") or m_jv.group("mname")
                    if sym and _is_polyglot_private_shape(sym):
                        private_syms.add(sym)
                continue

            # Headerless snippet fallback: check common patterns safely
            for py_pat in (_PY_PRIV_DEF_RE, _PY_PRIV_CLASS_RE):
                m_py = py_pat.match(raw)
                if m_py:
                    sym = m_py.group("name")
                    if len(sym) >= 4 and not _DUNDER_RE.match(sym):
                        private_syms.add(sym)
            if is_unindented:
                for p_pat in (_GO_PRIV_FUNC_RE, _GO_PRIV_DECL_RE):
                    m_go = p_pat.match(cleaned)
                    if m_go and _is_polyglot_private_shape(m_go.group("name")):
                        private_syms.add(m_go.group("name"))
            m_jv = _JAVA_PRIV_DECL_RE.match(raw)
            if m_jv:
                sym = m_jv.group("name") or m_jv.group("mname")
                if sym and _is_polyglot_private_shape(sym):
                    private_syms.add(sym)

    allowed = set(_IDENT_RE.findall(baseline_prompt)) | set(_IDENT_RE.findall(test_diff))
    return private_syms - allowed


def _is_code_token(tok: str) -> bool:
    return bool(_IDENT_FULL_RE.fullmatch(tok) or _OP_DELIM_CHAR_RE.search(tok))


def _collect_shingles(text: str, shingle_size: int, *, require_code_tokens: bool) -> set[tuple[str, ...]]:
    tokens = _CODE_TOKEN_RE.findall(text)
    if len(tokens) < shingle_size:
        return set()
    shingles: set[tuple[str, ...]] = set()
    for idx in range(len(tokens) - shingle_size + 1):
        window = tuple(tokens[idx : idx + shingle_size])
        if require_code_tokens and sum(1 for tok in window if _is_code_token(tok)) < 3:
            continue
        shingles.add(window)
    return shingles


def _strip_diff_markers_for_shingles(diff_text: str) -> str:
    cleaned_lines: list[str] = []
    for ln in diff_text.splitlines():
        if ln.startswith(("diff --git ", "index ", "--- ", "+++ ", "@@ ")):
            continue
        if ln.startswith(("+", "-", " ")):
            cleaned_lines.append(ln[1:])
        else:
            cleaned_lines.append(ln)
    return "\n".join(cleaned_lines)


def _brace_balance(text: str) -> int:
    depth = 0
    in_quote: str | None = None
    escaped = False
    n = len(text)
    for i, ch in enumerate(text):
        if in_quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'", "`"):
            in_quote = ch
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            break
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
    return depth


def _has_top_level_colon(text: str) -> bool:
    depth = 0
    in_quote: str | None = None
    escaped = False
    for ch in text:
        if in_quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
            continue
        if ch == "#":
            break
        if ch in ("(", "[", "{"):
            depth += 1
        elif ch in (")", "]", "}") and depth > 0:
            depth -= 1
        elif ch == ":" and depth == 0:
            return True
    return False


def _is_non_py_decl_line(raw: str, cleaned: str, lang: str | None) -> bool:
    is_unindented = raw == raw.lstrip(" \t")
    if is_unindented and _TOP_DECL_LINE_RE.match(cleaned):
        return True
    if not is_unindented and _INDENTED_DECL_LINE_RE.match(cleaned):
        return True
    for pat in _NON_PY_DECL_PATTERNS:
        is_go_pat = pat.pattern.startswith(_GO_TYPE_CONST_PREFIX)
        if is_go_pat and lang not in ("go", None):
            continue
        if (is_go_pat or pat.pattern.startswith(r"^func\s+")) and lang == "go" and not is_unindented:
            continue
        if pat.match(cleaned):
            return True
    return False


def extract_gt_body_shingles(
    gt_diff: str,
    test_diff: str,
    baseline_prompt: str = "",
    shingle_size: int = 6,
) -> set[tuple[str, ...]]:
    """Extract normalized N-token code shingles from added gt_diff function bodies excluding test/baseline."""
    if shingle_size < 1 or not gt_diff.strip():
        return set()

    gt_shingles: set[tuple[str, ...]] = set()
    for path, sec_lines in _split_diff_sections(gt_diff):
        if path is not None and classify_changed_path(path) != "source_code":
            continue
        lang = _lang_for_file(path)
        block_lines: list[str] = []

        in_block_comment = False
        in_py_docstring_quote: str | None = None
        in_decl_header = False
        decl_paren_depth = 0
        decl_is_py = False
        decl_block_kind: str | None = None
        decl_block_depth = 0
        py_class_indent: int | None = None
        py_def_indent: int | None = None

        def _flush_block() -> None:
            nonlocal block_lines
            if block_lines:
                gt_shingles.update(
                    _collect_shingles("\n".join(block_lines), shingle_size, require_code_tokens=True)
                )
                block_lines = []

        def _reset_state() -> None:
            nonlocal in_block_comment, in_py_docstring_quote, in_decl_header
            nonlocal decl_paren_depth, decl_is_py, decl_block_kind, decl_block_depth
            nonlocal py_class_indent, py_def_indent
            in_block_comment = False
            in_py_docstring_quote = None
            in_decl_header = False
            decl_paren_depth = 0
            decl_is_py = False
            decl_block_kind = None
            decl_block_depth = 0
            py_class_indent = None
            py_def_indent = None

        for ln in sec_lines:
            if ln.startswith(("diff --git ", "index ", "--- ", "+++ ", "@@ ")):
                _flush_block()
                _reset_state()
                continue
            if ln.startswith("-") and not ln.startswith("---"):
                _flush_block()
                continue
            is_added = ln.startswith("+") and not ln.startswith("+++")
            is_context = ln.startswith(" ")
            if not (is_added or is_context):
                _flush_block()
                continue
            if is_context:
                _flush_block()

            raw = ln[1:]
            stripped = raw.strip()
            if not stripped:
                _flush_block()
                continue

            # 1. Multi-line /* ... */ block comments (non-Python)
            if lang != "python":
                if in_block_comment:
                    _flush_block()
                    if "*/" in stripped:
                        in_block_comment = False
                    continue
                if stripped.startswith("/*"):
                    _flush_block()
                    if "*/" not in stripped[2:]:
                        in_block_comment = True
                    continue

            # 2. Single-line comments
            if stripped.startswith(("#", "//", "*", "*/")):
                _flush_block()
                continue

            # 3. Multi-line Python triple-quoted docstrings
            if lang == "python":
                if in_py_docstring_quote is not None:
                    _flush_block()
                    if in_py_docstring_quote in stripped:
                        in_py_docstring_quote = None
                    continue
                m_tq = _PY_TRIPLE_QUOTE_START_RE.match(stripped)
                if m_tq:
                    _flush_block()
                    q = m_tq.group(1)
                    rest = stripped[m_tq.end() :]
                    if q not in rest:
                        in_py_docstring_quote = q
                    continue

            cleaned = stripped if lang == "python" else _strip_inline_comment(stripped).strip()

            # 4. Active multi-line declaration header continuation
            if in_decl_header:
                _flush_block()
                decl_paren_depth += _paren_balance(cleaned)
                if decl_is_py:
                    if decl_paren_depth <= 0 and _has_top_level_colon(stripped):
                        in_decl_header = False
                        decl_paren_depth = 0
                elif decl_paren_depth <= 0:
                    in_decl_header = False
                    decl_paren_depth = 0
                continue

            # 5. Active declaration container block (struct/interface/enum/const-group/import-group)
            if decl_block_kind is not None:
                _flush_block()
                if decl_block_kind == "brace":
                    decl_block_depth += _brace_balance(cleaned)
                else:
                    decl_block_depth += _paren_balance(cleaned)
                if decl_block_depth <= 0:
                    decl_block_kind = None
                    decl_block_depth = 0
                continue

            # 6. Import / package / use statements (including multi-line paren imports)
            if _IMPORT_LINE_RE.match(stripped):
                _flush_block()
                p_bal = _paren_balance(cleaned)
                if p_bal > 0:
                    decl_block_kind = "paren"
                    decl_block_depth = p_bal
                continue

            # 7. Python-specific declaration & class-field tracking
            if lang == "python":
                indent = len(raw) - len(raw.lstrip(" \t"))
                if py_def_indent is not None and indent <= py_def_indent:
                    py_def_indent = None
                if py_class_indent is not None and indent <= py_class_indent:
                    py_class_indent = None

                if stripped.startswith("@"):
                    _flush_block()
                    p_bal = _paren_balance(stripped)
                    if p_bal > 0:
                        in_decl_header = True
                        decl_paren_depth = p_bal
                        decl_is_py = False
                    continue

                if _PY_CLASS_RE.match(stripped) or stripped.startswith("class "):
                    _flush_block()
                    py_class_indent = indent
                    py_def_indent = None
                    if not _has_top_level_colon(stripped):
                        in_decl_header = True
                        decl_paren_depth = max(0, _paren_balance(stripped))
                        decl_is_py = True
                    continue

                if _PY_DEF_RE.match(stripped):
                    _flush_block()
                    py_def_indent = indent
                    p_bal = _paren_balance(stripped)
                    if p_bal > 0 or not _has_top_level_colon(stripped):
                        in_decl_header = True
                        decl_paren_depth = max(0, p_bal)
                        decl_is_py = True
                    continue

                if py_def_indent is None:
                    if indent == 0:
                        if _PY_ANN_FIELD_RE.match(stripped):
                            _flush_block()
                            continue
                        m_asg = _PY_ASSIGN_RE.match(stripped)
                        if m_asg and _PY_ALL_CAPS_RE.match(m_asg.group("name")):
                            _flush_block()
                            continue
                    elif py_class_indent is not None and indent > py_class_indent:
                        if _PY_ANN_FIELD_RE.match(stripped) or _PY_ASSIGN_RE.match(stripped):
                            _flush_block()
                            continue

                if is_added:
                    block_lines.append(raw)
                continue

            # 8. Non-Python declaration blocks (Go const/var/import groups, struct/interface/enum blocks)
            is_unindented = raw == raw.lstrip(" \t")
            if is_unindented:
                if _DECL_BLOCK_PAREN_START_RE.match(cleaned):
                    _flush_block()
                    p_bal = _paren_balance(cleaned)
                    if p_bal > 0:
                        decl_block_kind = "paren"
                        decl_block_depth = p_bal
                    continue
                if any(pat.match(cleaned) for pat in _DECL_BLOCK_BRACE_PATTERNS):
                    _flush_block()
                    b_bal = _brace_balance(cleaned)
                    if b_bal > 0:
                        decl_block_kind = "brace"
                        decl_block_depth = b_bal
                    continue

            # 9. Non-Python declaration headers (single-line and multi-line)
            if _is_non_py_decl_line(raw, cleaned, lang):
                _flush_block()
                p_bal = _paren_balance(cleaned)
                if p_bal > 0:
                    in_decl_header = True
                    decl_paren_depth = p_bal
                    decl_is_py = False
                continue

            if is_added:
                block_lines.append(raw)
        _flush_block()

    if not gt_shingles:
        return set()

    excluded = _collect_shingles(
        _strip_diff_markers_for_shingles(test_diff), shingle_size, require_code_tokens=False
    )
    if baseline_prompt:
        excluded |= _collect_shingles(baseline_prompt, shingle_size, require_code_tokens=False)
    return gt_shingles - excluded


def build_refinement_prompt(
    *,
    baseline_prompt: str,
    meta: dict[str, Any],
    target_dirs: list[str],
    test_code_diff: str,
    public_contracts: list[str],
    required_flags: list[str],
    required_literals: list[str],
    prior_violations: tuple[str, ...] = (),
) -> str:
    """Assemble a zero-ground-truth-body synthesis prompt for the configured CLI adapter."""
    parts: list[str] = [
        "You are an expert software engineering technical writer.",
        "Rewrite the raw benchmark task below into a clear, self-contained, GitHub-issue-style "
        "specification in Markdown so an engineer can implement the exact public contract without "
        "guessing hidden requirements.",
        "",
        "## Strict Output Rules",
        "- Output ONLY the final Markdown document (no conversational preamble, no summary, no outer prose).",
        "- Start with a single `# <Clear Task Title>` H1 heading.",
        "- Include ALL six exact level-2 headings below in order, each with substantive content (>= 10 non-whitespace chars):",
        *[f"  - `{sec}`" for sec in REQUIRED_PROMPT_SECTIONS],
        "- Total document length must be between 200 and 24000 characters.",
        "- NEVER mention test file names, test paths, or test function/class names.",
        "- NEVER mention internal/private helper symbols or paste implementation code blocks.",
        "- NEVER include local workstation home paths or `.git/` paths.",
        "- Explicitly specify every required public symbol, CLI flag, exact version string, and observable output phrase.",
        "",
    ]

    meta_lines: list[str] = []
    for key in ("title", "category", "difficulty", "summary"):
        val = meta.get(key)
        if isinstance(val, str) and val.strip():
            meta_lines.append(f"- {key}: {val.strip()}")
    gaps = meta.get("prompt_gaps")
    if isinstance(gaps, list) and gaps:
        meta_lines.append("- prompt_gaps: " + "; ".join(str(g) for g in gaps[:10]))
    if meta_lines:
        parts.append("### Task Metadata")
        parts.extend(meta_lines)
        parts.append("")

    parts.append("### Original Commit-Mined Prompt")
    parts.append(baseline_prompt.strip() or "(empty)")
    parts.append("")

    parts.append("### Target Scope Directories")
    if target_dirs:
        parts.extend(f"- `{d}`" for d in target_dirs)
    else:
        parts.append("- (infer from problem context)")
    parts.append("")

    if public_contracts:
        parts.append("### Public API Signatures & Doc-Comments")
        parts.extend(f"- `{sig}`" for sig in public_contracts)
        parts.append("")

    if required_flags:
        parts.append("### Required CLI Flags")
        parts.extend(f"- `{flag}`" for flag in required_flags)
        parts.append("")

    if required_literals:
        parts.append("### Required Observable Strings & Versions")
        parts.extend(f"- `{lit}`" for lit in required_literals)
        parts.append("")

    if test_code_diff.strip():
        trimmed_diff = test_code_diff.strip()
        if len(trimmed_diff) > _TEST_DIFF_PROMPT_CAP:
            trimmed_diff = trimmed_diff[:_TEST_DIFF_PROMPT_CAP] + "\n... (truncated)"
        parts.append(
            "### Evaluation Test Diff (Behavioral Reference ONLY -- Do NOT Leak Test Names or File Paths)"
        )
        parts.append("```diff")
        parts.append(trimmed_diff)
        parts.append("```")
        parts.append("")

    if prior_violations:
        parts.append("## Previous Draft Validation Feedback")
        parts.append("The previous draft failed automated verification. Fix every item below:")
        parts.extend(f"- {item}" for item in prior_violations)
        parts.append("")

    return "\n".join(parts).strip() + "\n"


def _unwrap_outer_markdown_fence(text: str) -> str:
    stripped = text.strip()
    if not stripped:
        return ""
    lines = stripped.splitlines()
    if len(lines) < 2:
        return stripped
    m_open = _FENCE_OPEN_RE.match(lines[0].strip())
    m_close = _FENCE_CLOSE_RE.match(lines[-1].strip())
    if not m_open or not m_close:
        return stripped
    open_ticks = m_open.group(1)
    info = m_open.group(2).strip().lower()
    close_ticks = m_close.group(1)
    if len(close_ticks) < len(open_ticks):
        return stripped
    if info not in ("", "markdown", "md"):
        return stripped

    inner = lines[1:-1]
    inner_fence_lines = [ln.strip() for ln in inner if ln.strip().startswith("```")]
    if not inner_fence_lines:
        return "\n".join(inner).strip()
    if len(inner_fence_lines) % 2 != 0:
        return stripped
    if info in ("markdown", "md") or len(open_ticks) >= 4:
        return "\n".join(inner).strip()
    # Bare ``` outer fence with inner fences: only unwrap when the first inner fence has a language tag.
    m_first = _FENCE_OPEN_RE.match(inner_fence_lines[0])
    if m_first and m_first.group(2).strip():
        return "\n".join(inner).strip()
    return stripped


def _finalize_extracted_markdown(text: str) -> str:
    unwrapped = _unwrap_outer_markdown_fence(text)
    if not unwrapped:
        return ""
    return unwrapped.rstrip() + "\n"


def _extract_text_from_value(val: Any) -> str:
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, list):
        chunks: list[str] = []
        for elem in val:
            if isinstance(elem, dict):
                btype = str(elem.get("type") or "").strip().lower()
                if btype in _SKIP_BLOCK_TYPES:
                    continue
                for k in ("text", "content", "value"):
                    if k in elem:
                        part = _extract_text_from_value(elem[k])
                        if part:
                            chunks.append(part)
                            break
            else:
                part = _extract_text_from_value(elem)
                if part:
                    chunks.append(part)
        return "\n\n".join(chunks).strip()
    if isinstance(val, dict):
        vtype = str(val.get("type") or "").strip().lower()
        if vtype in _SKIP_BLOCK_TYPES:
            return ""
        for k in _JSON_TEXT_PRIORITY_KEYS:
            if k in val:
                part = _extract_text_from_value(val[k])
                if part:
                    return part
    return ""


def _extract_text_from_json_obj(obj: dict[str, Any]) -> str:
    for key in _JSON_TEXT_PRIORITY_KEYS:
        if key in obj:
            extracted = _extract_text_from_value(obj[key])
            if extracted:
                return extracted
    return ""


def _resolve_conv_id_transcript(conv_id: Any) -> Path | None:
    if not _is_safe_conversation_id(conv_id):
        return None
    cid = str(conv_id).strip()
    for bdir in resolve_brain_dirs():
        cand = _resolve_transcript_file(bdir / cid)
        if cand.is_file():
            return cand
    return None


def _extract_from_transcript_file(t_path: Path) -> str:
    if not t_path.is_file():
        return ""
    try:
        raw_lines = t_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return ""
    last_text = ""
    for raw_ln in raw_lines:
        ln = raw_ln.strip()
        if not ln or not (ln.startswith("{") and ln.endswith("}")):
            continue
        try:
            obj = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("type") == "PLANNER_RESPONSE":
            for key in ("content", "text", "response"):
                if key in obj:
                    candidate = _extract_text_from_value(obj[key])
                    if candidate:
                        last_text = candidate
                        break
    return last_text


def extract_synthesized_markdown(
    stdout: str,
    transcript_path: str | Path | None = None,
) -> str:
    """Extract Markdown deterministically across JSON, JSONL, transcript fallback, and plain text."""
    stripped = (stdout or "").strip()
    resolved_conv_transcript: Path | None = None
    is_structured_json = False

    # Step 1: Single compact or pretty JSON object
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            whole = json.loads(stripped)
        except json.JSONDecodeError:
            whole = None
        if isinstance(whole, dict):
            is_structured_json = True
            conv_t = _resolve_conv_id_transcript(whole.get("conversation_id"))
            if conv_t is not None:
                resolved_conv_transcript = conv_t
            ev_type = str(whole.get("type") or "").strip().lower()
            item = whole.get("item")
            if isinstance(item, dict):
                itype = str(item.get("type") or "").strip().lower()
                if itype not in _SKIP_ITEM_TYPES:
                    cand = _extract_text_from_json_obj(item)
                    if cand:
                        return _finalize_extracted_markdown(cand)
            elif ev_type not in _SKIP_EVENT_TYPES:
                cand = _extract_text_from_json_obj(whole)
                if cand:
                    return _finalize_extracted_markdown(cand)

    # Step 2: JSONL stream (only when Step 1 did not parse as a single JSON dict)
    if not is_structured_json and stripped:
        non_empty = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
        parsed_objs: list[dict[str, Any]] = []
        first_is_json_dict = False
        for idx, ln in enumerate(non_empty):
            if ln.startswith("{") and ln.endswith("}"):
                try:
                    obj = json.loads(ln)
                except json.JSONDecodeError:
                    obj = None
                if isinstance(obj, dict):
                    parsed_objs.append(obj)
                    if idx == 0:
                        first_is_json_dict = True
        has_md_markers = any(ln.startswith(("# ", "## ", "```")) for ln in non_empty)
        has_event_objs = any(
            any(k in obj for k in ("type", "item", "conversation_id", "result", "response", "message"))
            for obj in parsed_objs
        )
        if parsed_objs and (
            len(parsed_objs) == len(non_empty)
            or first_is_json_dict
            or (not has_md_markers and has_event_objs)
        ):
            is_structured_json = True
            preferred_texts: list[str] = []
            fallback_texts: list[str] = []
            for obj in parsed_objs:
                if resolved_conv_transcript is None and "conversation_id" in obj:
                    conv_t = _resolve_conv_id_transcript(obj.get("conversation_id"))
                    if conv_t is not None:
                        resolved_conv_transcript = conv_t
                ev_type = str(obj.get("type") or "").strip().lower()
                role = str(obj.get("role") or "").strip().lower()
                if ev_type in _SKIP_EVENT_TYPES or role in ("user", "system", "tool"):
                    continue
                item = obj.get("item")
                if isinstance(item, dict):
                    itype = str(item.get("type") or "").strip().lower()
                    if itype in _SKIP_ITEM_TYPES:
                        continue
                    txt = _extract_text_from_json_obj(item)
                    if txt:
                        if itype in _PREFERRED_ITEM_TYPES:
                            preferred_texts.append(txt)
                        else:
                            fallback_texts.append(txt)
                    continue
                txt = _extract_text_from_json_obj(obj)
                if txt:
                    if ev_type in _PREFERRED_EVENT_TYPES or role == "assistant":
                        preferred_texts.append(txt)
                    else:
                        fallback_texts.append(txt)
            chosen = preferred_texts[-1] if preferred_texts else (fallback_texts[-1] if fallback_texts else "")
            if chosen:
                return _finalize_extracted_markdown(chosen)

    # Step 3: Transcript fallback (conversation_id transcript preferred, then explicit transcript_path)
    candidates: list[Path] = []
    if resolved_conv_transcript is not None:
        candidates.append(resolved_conv_transcript)
    if transcript_path is not None:
        candidates.append(Path(transcript_path))
    for cand_path in candidates:
        t_text = _extract_from_transcript_file(cand_path)
        if t_text:
            return _finalize_extracted_markdown(t_text)

    # Step 4: Plain-text fallback when stdout is NOT structured JSON/JSONL
    if is_structured_json or not stripped:
        return ""
    return _finalize_extracted_markdown(stripped)


def _extract_test_symbols_from_diff(test_diff: str) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    expect_rust_test_fn = False
    for raw_ln in test_diff.splitlines():
        if raw_ln.startswith(("diff --git ", "index ", "--- ", "+++ ", "@@ ")):
            expect_rust_test_fn = False
            continue
        code = raw_ln[1:] if raw_ln.startswith(("+", "-", " ")) else raw_ln
        if _RUST_TEST_ATTR_RE.match(code):
            expect_rust_test_fn = True
            continue
        if expect_rust_test_fn:
            m_rf = _RUST_FN_NAME_RE.search(code)
            if m_rf:
                sym = m_rf.group("name")
                if sym not in seen:
                    seen.add(sym)
                    names.append(sym)
                expect_rust_test_fn = False
                continue
            if code.strip() and not code.strip().startswith(("#[", "//")):
                expect_rust_test_fn = False
        for pat in _TEST_SYMBOL_PATTERNS:
            for m in pat.finditer(code):
                sym = m.group("name")
                if sym not in seen:
                    seen.add(sym)
                    names.append(sym)
    return names


def _parse_markdown_sections(draft: str) -> tuple[bool, dict[str, str]]:
    """Return (has_h1, {exact_h2_heading: body_text}) ignoring headings inside fenced code blocks."""
    has_h1 = False
    sections: dict[str, str] = {}
    active_h2: str | None = None
    active_lines: list[str] = []
    in_fence = False
    fence_ticks = 0

    def _flush() -> None:
        nonlocal active_h2, active_lines
        if active_h2 is not None and active_h2 not in sections:
            sections[active_h2] = "\n".join(active_lines)
        active_h2 = None
        active_lines = []

    for ln in draft.splitlines():
        s = ln.strip()
        if not in_fence:
            m_open = _FENCE_OPEN_RE.match(s)
            if m_open:
                in_fence = True
                fence_ticks = len(m_open.group(1))
                if active_h2 is not None:
                    active_lines.append(ln)
                continue
        else:
            m_close = _FENCE_CLOSE_RE.match(s)
            if m_close and len(m_close.group(1)) >= fence_ticks:
                in_fence = False
                fence_ticks = 0
            if active_h2 is not None:
                active_lines.append(ln)
            continue

        if _H1_HEADING_RE.match(s):
            _flush()
            has_h1 = True
            continue
        if _H2_HEADING_RE.match(s):
            _flush()
            active_h2 = s
            continue
        if active_h2 is not None:
            active_lines.append(ln)

    _flush()
    return has_h1, sections


def verify_synthesized_prompt(
    draft: str,
    *,
    test_diff: str,
    gt_diff: str,
    baseline_prompt: str,
    required_symbols: list[str],
    required_flags: list[str],
    required_literals: list[str],
) -> GateResult:
    """Run Anti-Leakage, 6-Section Structure, and Public Contract Coverage checks deterministically."""
    leakage_violations: list[str] = []
    structure_violations: list[str] = []
    coverage_violations: list[str] = []
    seen_leak: set[str] = set()

    def _add_leak(msg: str) -> None:
        if msg not in seen_leak:
            seen_leak.add(msg)
            leakage_violations.append(msg)

    # 1. Anti-Leakage Gate
    test_file_paths = [
        p
        for p, _lines in _split_diff_sections(test_diff)
        if p is not None and classify_changed_path(p) == "test_code"
    ]
    flagged_test_files: set[str] = set()
    for path in test_file_paths:
        basename = Path(path).name
        if re.search(rf"(?<![A-Za-z0-9_.-]){re.escape(path)}(?![A-Za-z0-9_.-])", draft):
            flagged_test_files.add(basename)
            _add_leak(f"leakage:test_file: {path}")
        elif re.search(rf"(?<![A-Za-z0-9_.-]){re.escape(basename)}(?![A-Za-z0-9_.-])", draft):
            flagged_test_files.add(basename)
            _add_leak(f"leakage:test_file: {basename}")

    for m_tf in _GENERIC_TEST_FILE_RE.finditer(draft):
        matched_tf = m_tf.group(0)
        if matched_tf not in flagged_test_files:
            flagged_test_files.add(matched_tf)
            _add_leak(f"leakage:test_file: {matched_tf}")

    for test_sym in _extract_test_symbols_from_diff(test_diff):
        if re.search(rf"\b{re.escape(test_sym)}\b", draft):
            _add_leak(f"leakage:test_symbol: {test_sym}")

    private_syms = extract_private_symbols_from_diff(gt_diff, baseline_prompt, test_diff)
    for priv_sym in sorted(private_syms):
        if re.search(rf"\b{re.escape(priv_sym)}\b", draft):
            _add_leak(f"leakage:private_symbol: {priv_sym}")

    gt_shingles = extract_gt_body_shingles(
        gt_diff, test_diff, baseline_prompt=baseline_prompt, shingle_size=6
    )
    if gt_shingles:
        draft_shingles = _collect_shingles(draft, 6, require_code_tokens=False)
        overlap = draft_shingles & gt_shingles
        if overlap:
            _add_leak(
                f"leakage:gt_body_shingle: detected {len(overlap)} overlapping 6-token implementation code sequence(s)"
            )

    for lp_pat in _LOCAL_PATH_PATTERNS:
        for m_lp in lp_pat.finditer(draft):
            _add_leak(f"leakage:local_path: {m_lp.group(0)}")

    # 2. 6-Section Structure Gate
    draft_stripped = draft.strip()
    if len(draft_stripped) < _PROMPT_MIN_LEN:
        structure_violations.append(
            f"structure:too_short: length {len(draft_stripped)} < {_PROMPT_MIN_LEN} chars"
        )
    elif len(draft_stripped) > _PROMPT_MAX_LEN:
        structure_violations.append(
            f"structure:too_long: length {len(draft_stripped)} > {_PROMPT_MAX_LEN} chars"
        )

    has_h1, parsed_sections = _parse_markdown_sections(draft)
    if not has_h1:
        structure_violations.append(
            "structure:missing_h1_title: prompt must start with a '# <Title>' H1 heading"
        )

    for req_sec in REQUIRED_PROMPT_SECTIONS:
        if req_sec not in parsed_sections:
            structure_violations.append(f"structure:missing_section: {req_sec}")
        else:
            non_ws_len = len(re.sub(r"\s+", "", parsed_sections[req_sec]))
            if non_ws_len < _SECTION_MIN_NON_WS:
                structure_violations.append(
                    f"structure:empty_section: {req_sec} ({non_ws_len} < {_SECTION_MIN_NON_WS} non-whitespace chars)"
                )

    # 3. Public Contract Coverage Gate
    draft_lower = draft.lower()
    for sym in required_symbols:
        if sym and re.search(rf"\b{re.escape(sym)}\b", draft) is None:
            coverage_violations.append(f"coverage:missing_symbol: {sym}")

    for flag in required_flags:
        if flag and not _cli_flag_mentioned(flag, draft):
            coverage_violations.append(f"coverage:missing_cli_flag: {flag}")

    for lit in required_literals:
        if not lit:
            continue
        if _VERSION_LITERAL_RE.fullmatch(lit):
            if lit not in draft:
                coverage_violations.append(f"coverage:missing_literal: {lit}")
        else:
            if lit.lower() not in draft_lower:
                coverage_violations.append(f"coverage:missing_literal: {lit}")

    passed = not (leakage_violations or structure_violations or coverage_violations)
    return GateResult(
        passed=passed,
        leakage_violations=tuple(leakage_violations),
        structure_violations=tuple(structure_violations),
        coverage_violations=tuple(coverage_violations),
    )


def _derive_target_dirs(gt_diff: str, meta: dict[str, Any]) -> list[str]:
    """Derive unique parent directories strictly from source_code files in gt_diff (or meta.files fallback)."""
    src_paths = [
        p
        for p, _lines in _split_diff_sections(gt_diff)
        if p is not None and classify_changed_path(p) == "source_code"
    ]
    if not src_paths:
        raw_files = meta.get("files")
        candidates: list[str] = []
        if isinstance(raw_files, str) and raw_files.strip():
            cleaned = re.sub(r"\s*\(\+more\)\s*$", "", raw_files.strip(), flags=re.IGNORECASE)
            for tok in re.split(r"[,|]", cleaned):
                part = tok.strip().strip("`").strip()
                if part:
                    candidates.append(part)
        elif isinstance(raw_files, list):
            candidates.extend(str(x).strip().strip("`") for x in raw_files if isinstance(x, str))
        src_paths = [p for p in candidates if p and classify_changed_path(p) == "source_code"]

    dirs = {Path(p).parent.as_posix() for p in src_paths}
    return sorted(dirs)


def _format_retry_feedback(gate: GateResult) -> tuple[str, ...]:
    """Build deterministic retry feedback naming violation categories and missing public contracts without GT code."""
    feedback: list[str] = []
    seen: set[str] = set()

    def _add(item: str) -> None:
        if item not in seen:
            seen.add(item)
            feedback.append(item)

    leakage_guidance = {
        "leakage:test_file": "leakage:test_file: remove all test file paths and test basenames",
        "leakage:test_symbol": "leakage:test_symbol: remove all test function and test class names",
        "leakage:private_symbol": (
            "leakage:private_symbol: remove unexported/private helper names not in the public contract"
        ),
        "leakage:gt_body_shingle": (
            "leakage:gt_body_shingle: describe behavior in prose without pasting implementation code sequences"
        ),
        "leakage:local_path": "leakage:local_path: remove workstation home paths and .git/ references",
    }
    for violation in gate.leakage_violations:
        matched_cat = False
        for prefix, guidance in leakage_guidance.items():
            if violation.startswith(prefix):
                _add(guidance)
                matched_cat = True
                break
        if not matched_cat:
            _add("leakage: remove leaked test or internal implementation details")

    for violation in gate.structure_violations:
        _add(violation)
    for violation in gate.coverage_violations:
        _add(violation)
    return tuple(feedback)


def _format_rejected_markdown(
    *,
    task_id: str,
    tool: str,
    model: str,
    attempts: int,
    error: str | None,
    violations: tuple[str, ...],
    last_draft: str,
) -> str:
    lines: list[str] = [
        f"# Rejected Prompt Draft: {task_id}",
        "",
        f"- Synthesizer: `{tool}:{model}`",
        f"- Attempts: {attempts}",
        f"- Error: {error or 'none'}",
        "",
        "## Rejection Reasons",
    ]
    if violations:
        lines.extend(f"- {v}" for v in violations)
    elif error:
        lines.append(f"- {error}")
    else:
        lines.append("- Verification gate rejected draft.")
    lines.extend(["", "## Last Draft", ""])
    lines.append(last_draft.strip() if last_draft.strip() else "(empty)")
    return "\n".join(lines).rstrip() + "\n"


class TaskPromptRefiner:
    """Opt-in filesystem-isolated prompt synthesizer and verification gate runner."""

    def __init__(self) -> None:
        pass

    def refine_tasks(self, tasks_dir: Path, config: RefineConfig) -> RefineSummary:
        """Refine targeted tasks inside tasks_dir under strict empty-directory isolation."""
        target_dirs = validate_refine_config(config, tasks_dir)
        model_label = config.model.strip()
        adapter = (
            None
            if config.dry_run
            else create_adapter(
                MatrixEntry(
                    tool=config.tool,
                    model=model_label,
                    command_template=config.command_template,
                    argv=config.argv,
                    env=dict(config.env),
                )
            )
        )

        results: list[TaskRefineResult] = []
        max_attempts = 1 + config.max_retries

        for task_dir in target_dirs:
            task_id = task_dir.name
            meta_path = task_dir / "meta.json"
            meta_exists = meta_path.is_file()
            meta: dict[str, Any] = {}
            if meta_exists:
                try:
                    raw_meta = json.loads(meta_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
                    results.append(
                        TaskRefineResult(
                            task_id=task_id,
                            status="failed",
                            attempts=0,
                            prompt_quality="unknown",
                            violations=(),
                            error=f"Invalid meta.json: {exc}",
                        )
                    )
                    continue
                if not isinstance(raw_meta, dict):
                    results.append(
                        TaskRefineResult(
                            task_id=task_id,
                            status="failed",
                            attempts=0,
                            prompt_quality="unknown",
                            violations=(),
                            error="Invalid meta.json: expected JSON object",
                        )
                    )
                    continue
                meta = dict(raw_meta)

            raw_quality = meta.get("prompt_quality")
            prior_quality = (
                raw_quality if raw_quality in ("ready", "needs_review") else "unknown"
            )

            if config.only_needs_review and prior_quality != "needs_review":
                results.append(
                    TaskRefineResult(
                        task_id=task_id,
                        status="skipped",
                        attempts=0,
                        prompt_quality=prior_quality,
                        violations=(),
                        error=None,
                    )
                )
                continue

            prompt_path = task_dir / "prompt.md"
            raw_backup_path = task_dir / "prompt.raw.md"
            rejected_path = task_dir / "prompt.rejected.md"
            baseline_path = raw_backup_path if raw_backup_path.is_file() else prompt_path
            baseline_prompt = baseline_path.read_text(encoding="utf-8")

            test_patch_path = task_dir / "test_patch.diff"
            eval_patch_path = task_dir / "eval_patch.diff"
            if test_patch_path.is_file():
                test_diff = test_patch_path.read_text(encoding="utf-8", errors="replace")
            elif eval_patch_path.is_file():
                test_diff = eval_patch_path.read_text(encoding="utf-8", errors="replace")
            else:
                test_diff = ""

            gt_patch_path = task_dir / "ground_truth.diff"
            gt_diff = (
                gt_patch_path.read_text(encoding="utf-8", errors="replace")
                if gt_patch_path.is_file()
                else ""
            )

            test_code_diff = filter_test_code_diff(test_diff)
            public_contracts, required_symbols = extract_public_contracts_from_diff(
                gt_diff, test_diff
            )
            required_flags = _extract_test_cli_flags(test_code_diff)
            required_literals = _extract_test_contract_literals(test_code_diff, gt_diff or None)
            scope_dirs = _derive_target_dirs(gt_diff, meta)

            if config.dry_run:
                results.append(
                    TaskRefineResult(
                        task_id=task_id,
                        status="dry_run",
                        attempts=0,
                        prompt_quality=prior_quality,
                        violations=(),
                        error=None,
                    )
                )
                continue

            assert adapter is not None
            prior_violations: tuple[str, ...] = ()
            last_draft = ""
            last_violations: tuple[str, ...] = ()
            last_error: str | None = None
            attempts_used = 0
            refined_ok = False

            for attempt in range(1, max_attempts + 1):
                attempts_used = attempt
                synth_prompt = build_refinement_prompt(
                    baseline_prompt=baseline_prompt,
                    meta=meta,
                    target_dirs=scope_dirs,
                    test_code_diff=test_code_diff,
                    public_contracts=public_contracts,
                    required_flags=required_flags,
                    required_literals=required_literals,
                    prior_violations=prior_violations,
                )

                try:
                    with tempfile.TemporaryDirectory(prefix="swe_ai_bench_refine_") as tmp_dir:
                        exec_res = adapter.execute(
                            worktree_path=Path(tmp_dir),
                            prompt=synth_prompt,
                            model=model_label,
                            timeout_seconds=config.timeout_seconds,
                            extra_env=dict(config.env),
                            stream_progress=False,
                            concurrent_mode=False,
                        )
                except Exception as exc:
                    last_error = f"Adapter execution error: {exc}"
                    last_draft = ""
                    last_violations = (f"adapter:error: {last_error}",)
                    prior_violations = (
                        "adapter:error: previous attempt raised an execution error; return ONLY the 6-section Markdown prompt",
                    )
                    continue

                timed_out = bool(exec_res.get("timed_out", False))
                raw_rc = exec_res.get("tool_exit_code")
                exit_code = (
                    int(raw_rc)
                    if isinstance(raw_rc, int) and not isinstance(raw_rc, bool)
                    else -1
                )

                if timed_out:
                    last_error = f"Adapter timed out after {config.timeout_seconds}s"
                    last_draft = ""
                    last_violations = (f"adapter:timeout: {last_error}",)
                    prior_violations = (
                        "adapter:timeout: previous attempt timed out; respond concisely with ONLY the 6-section Markdown prompt",
                    )
                    continue

                if exit_code != 0:
                    stderr_snippet = " ".join(str(exec_res.get("stderr") or "").split())[:240]
                    last_error = f"Adapter exited with code {exit_code}" + (
                        f": {stderr_snippet}" if stderr_snippet else ""
                    )
                    last_draft = ""
                    last_violations = (f"adapter:exit_{exit_code}: {last_error}",)
                    prior_violations = (
                        f"adapter:exit_{exit_code}: previous attempt failed with exit code {exit_code}; "
                        "return ONLY the 6-section Markdown prompt",
                    )
                    continue

                draft = extract_synthesized_markdown(
                    str(exec_res.get("stdout") or ""),
                    transcript_path=exec_res.get("transcript_path"),
                )
                last_draft = draft
                if not draft.strip():
                    last_error = "Adapter returned empty output"
                    last_violations = (
                        "output:empty: no synthesized Markdown could be extracted from adapter output",
                    )
                    prior_violations = last_violations
                    continue

                gate = verify_synthesized_prompt(
                    draft,
                    test_diff=test_diff,
                    gt_diff=gt_diff,
                    baseline_prompt=baseline_prompt,
                    required_symbols=required_symbols,
                    required_flags=required_flags,
                    required_literals=required_literals,
                )
                if gate.passed:
                    if not raw_backup_path.is_file():
                        _atomic_write_text(
                            raw_backup_path, prompt_path.read_text(encoding="utf-8")
                        )
                    _atomic_write_text(prompt_path, draft)
                    if rejected_path.exists():
                        try:
                            rejected_path.unlink()
                        except OSError:
                            pass
                    updated_meta = dict(meta)
                    updated_meta["prompt_quality"] = "ready"
                    updated_meta["prompt_gaps"] = []
                    updated_meta["prompt_source"] = "synthesized"
                    updated_meta["prompt_synthesizer"] = f"{config.tool}:{model_label}"
                    _atomic_write_text(
                        meta_path,
                        json.dumps(updated_meta, indent=2, ensure_ascii=False) + "\n",
                    )
                    results.append(
                        TaskRefineResult(
                            task_id=task_id,
                            status="refined",
                            attempts=attempts_used,
                            prompt_quality="ready",
                            violations=(),
                            error=None,
                        )
                    )
                    refined_ok = True
                    break

                last_error = None
                last_violations = gate.all_violations
                prior_violations = _format_retry_feedback(gate)

            if not refined_ok:
                rejected_md = _format_rejected_markdown(
                    task_id=task_id,
                    tool=config.tool,
                    model=model_label,
                    attempts=attempts_used,
                    error=last_error,
                    violations=last_violations,
                    last_draft=last_draft,
                )
                _atomic_write_text(rejected_path, rejected_md)

                final_quality = prior_quality
                if prior_quality != "ready" and meta_exists:
                    final_quality = "needs_review"
                    if meta.get("prompt_quality") != "needs_review":
                        updated_meta = dict(meta)
                        updated_meta["prompt_quality"] = "needs_review"
                        _atomic_write_text(
                            meta_path,
                            json.dumps(updated_meta, indent=2, ensure_ascii=False) + "\n",
                        )

                results.append(
                    TaskRefineResult(
                        task_id=task_id,
                        status="failed",
                        attempts=attempts_used,
                        prompt_quality=final_quality,
                        violations=last_violations,
                        error=last_error,
                    )
                )

        return RefineSummary(
            tasks_dir=tasks_dir,
            tool=config.tool,
            model=model_label,
            results=results,
        )



