"""Task catalog loader, scaffolder, and representative Git commit history task miner."""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
import fnmatch
import hashlib
import json
import math
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
from typing import Any

from swe_ai_bench.models import MatrixEntry, TaskSpec
from swe_ai_bench.sandbox import WorktreeSandbox, _clean_git_env


REJECTION_REASON_KEYS: tuple[str, ...] = (
    "root_commit",
    "already_mined",
    "noise_commit",
    "binary_or_empty_diff",
    "manifest_change",
    "no_source_code",
    "no_test_code",
    "path_filter",
    "mixed_stacks",
    "size_bounds",
    "no_test_additions",
    "verify_no_test_cmd",
    "patch_check_failed",
    "verify_base_passed",
    "verify_oracle_failed",
    "verify_timeout",
    "prompt_not_ready",
)

_SOURCE_EXT_TO_LANG: dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".rb": "ruby",
    ".c": "cpp",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".h": "cpp",
    ".hh": "cpp",
    ".hpp": "cpp",
    ".cs": "csharp",
    ".php": "php",
    ".swift": "swift",
    ".scala": "scala",
    ".sh": "shell",
    ".bash": "shell",
    ".zsh": "shell",
}

VALID_LANGUAGES: frozenset[str] = frozenset(_SOURCE_EXT_TO_LANG.values())

_NOISE_DIRS: frozenset[str] = frozenset(
    {
        "docs",
        "doc",
        ".github",
        ".gitlab",
        ".circleci",
        ".vscode",
        ".idea",
        ".sdlc",
        ".agents",
        ".claude",
        "node_modules",
        "dist",
        "build",
        "vendor",
        "__pycache__",
        ".venv",
        "examples",
    }
)

_TEST_DIRS: frozenset[str] = frozenset(
    {"test", "tests", "__tests__", "spec", "specs", "e2e"}
)

_MANIFEST_BASENAMES: frozenset[str] = frozenset(
    {
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "requirements.txt",
        "package.json",
        "cargo.toml",
        "go.mod",
        "gemfile",
        "pom.xml",
        "build.gradle",
        "build.gradle.kts",
        "composer.json",
    }
)

_MANIFEST_REQ_RE = re.compile(r"^requirements.*\.txt$")

_NOISE_BASENAMES: frozenset[str] = frozenset(
    {
        "readme",
        "readme.md",
        "readme.rst",
        "changelog",
        "changelog.md",
        "license",
        "license.md",
        ".gitignore",
        ".gitattributes",
        ".editorconfig",
        ".dockerignore",
        "uv.lock",
        "poetry.lock",
        "pipfile.lock",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "cargo.lock",
        "go.sum",
        "gemfile.lock",
        "composer.lock",
        "flake.lock",
    }
)

_NOISE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".md",
        ".mdx",
        ".rst",
        ".txt",
        ".adoc",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".svg",
        ".ico",
        ".webp",
        ".pdf",
        ".zip",
        ".tar",
        ".gz",
        ".woff",
        ".woff2",
        ".ttf",
        ".eot",
        ".mp4",
        ".mp3",
        ".wav",
        ".pyc",
        ".pyo",
        ".so",
        ".dylib",
        ".dll",
        ".exe",
        ".sqlite",
        ".db",
        ".lock",
        ".snap",
        ".map",
    }
)

_TEST_DOC_EXTENSIONS: frozenset[str] = frozenset({".md", ".mdx", ".rst", ".adoc", ".snap"})

_LOWER_TEST_SUFFIXES: tuple[str, ...] = (
    "_test.py",
    ".test.ts",
    ".test.tsx",
    ".test.js",
    ".test.jsx",
    ".test.mjs",
    ".test.cjs",
    ".spec.ts",
    ".spec.tsx",
    ".spec.js",
    ".spec.jsx",
    ".spec.mjs",
    ".spec.cjs",
    "_test.go",
    "_test.rs",
    "_spec.rb",
    "_test.rb",
    "_test.cc",
    "_test.cpp",
    "_test.cxx",
    "_unittest.cc",
    "_unittest.cpp",
)

_CAMEL_TEST_SUFFIXES: tuple[str, ...] = (
    "Test.java",
    "Tests.java",
    "IT.java",
    "Test.kt",
    "Spec.kt",
    "Test.cs",
    "Tests.cs",
    "Test.php",
)

_NOISE_COMMIT_RE = re.compile(
    r'^(?:revert\s+"|revert:|wip\b|fixup!|squash!|amend!|'
    r"(?:chore|docs|style|ci|build)(?:\([^)]*\))?!?:|"
    r"bump\s+version\b|release\s+v?\d)",
    re.IGNORECASE,
)

_TRAILER_LINE_RE = re.compile(
    r"^(?:Signed-off-by|Co-authored-by|Reviewed-by|Acked-by|Tested-by|"
    r"Change-Id|Reviewed-on|Commit-Queue|Bug|Issue|Fixes|Closes|Feature-map):\s+.*$",
    re.IGNORECASE,
)

_CONV_BUGFIX_RE = re.compile(r"^(?:fix|bugfix|hotfix|sec|security)(?:\([^)]*\))?!?:", re.IGNORECASE)
_CONV_FEATURE_RE = re.compile(r"^(?:feat|feature)(?:\([^)]*\))?!?:", re.IGNORECASE)
_CONV_REFACTOR_RE = re.compile(r"^(?:refactor|perf)(?:\([^)]*\))?!?:", re.IGNORECASE)

_KW_BUGFIX_RE = re.compile(
    r"\b(?:fix|fixes|fixed|bug|crash|regression|panic|race|leak|broken|prevent)\b",
    re.IGNORECASE,
)
_KW_REFACTOR_RE = re.compile(
    r"\b(?:refactor|simplify|extract|reorganize|clean\s+up|deduplicate|consolidate|optimize)\b",
    re.IGNORECASE,
)
_KW_FEATURE_RE = re.compile(
    r"\b(?:add|adds|added|implement|introduce|support|enable|create)\b",
    re.IGNORECASE,
)

_EXPECTED_INTERFACE_CAP = 25
_DOC_COMMENT_MAX_LEN = 140

_MERGE_BOILERPLATE_LINE_RE = re.compile(
    r"^(?:Merge pull request #\d+ from .*|Merge branch '.*' into .*|See merge request .*)$",
    re.IGNORECASE,
)

_DOC_DIRECTIVE_RE = re.compile(
    r"^(?:go:|nolint\b|eslint-|@ts-|noqa\b|type:\s*ignore\b|pragma:|pyright:|"
    + r"(?:TO" + r"DO|FIX" + r"ME|XXX|HACK)(?:\b|:))",
    re.IGNORECASE,
)

_PY_ALL_CAPS_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,}$")
_PY_ENUM_BASES: frozenset[str] = frozenset({"Enum", "IntEnum", "StrEnum", "Flag", "IntFlag", "ReprEnum"})

_NON_PY_IGNORED_PARAM_TOKENS: frozenset[str] = frozenset(
    {
        "string",
        "int",
        "int8",
        "int16",
        "int32",
        "int64",
        "uint",
        "uint8",
        "uint16",
        "uint32",
        "uint64",
        "uintptr",
        "bool",
        "boolean",
        "float",
        "float32",
        "float64",
        "byte",
        "rune",
        "error",
        "any",
        "void",
        "number",
        "str",
        "usize",
        "isize",
        "i8",
        "i16",
        "i32",
        "i64",
        "u8",
        "u16",
        "u32",
        "u64",
        "f32",
        "f64",
        "char",
        "double",
        "long",
        "short",
        "object",
        "unknown",
        "never",
        "null",
        "nil",
        "undefined",
        "true",
        "false",
        "context",
        "Context",
        "T",
        "K",
        "V",
        "E",
        "R",
        "self",
        "cls",
        "mut",
        "this",
        "readonly",
        "public",
        "private",
        "protected",
        "in",
        "out",
        "ref",
        "const",
        "final",
        "var",
        "val",
        "func",
        "fn",
        "type",
        "struct",
        "interface",
        "chan",
        "map",
    }
)

_GO_FUNC_PAT = re.compile(r"^func\s+(?:\([^)]+\)\s*)?(?P<name>[A-Z]\w*)")
_GO_TYPE_CONST_VAR_PAT = re.compile(r"^(?:type|const|var)\s+(?P<name>[A-Z]\w*)\b")

_NON_PY_DECL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"^export\s+(?:default\s+)?(?:async\s+)?(?:const\s+enum|function|class|interface|type|const|enum|let|var)\s+(?P<name>[A-Za-z_]\w*)"
    ),
    _GO_FUNC_PAT,
    _GO_TYPE_CONST_VAR_PAT,
    re.compile(
        r"^pub(?:\([^)]+\))?\s+(?:async\s+)?(?:fn|struct|enum|trait|const|static|type)\s+(?P<name>[A-Za-z_]\w*)"
    ),
    re.compile(
        r"^public\s+(?:static\s+)?(?:(?:final|abstract|readonly|sealed|synchronized|async)\s+)*"
        r"(?:(?:class|interface|enum|record)\s+(?P<type_name>[A-Za-z_]\w*)|"
        r"[\w<>\[\], ?]+\s+(?P<method_name>[A-Za-z_]\w*)\s*\()"
    ),
    re.compile(
        r"^public\s+(?:static\s+(?:final|readonly)|final\s+static|const)\s+"
        r"[\w<>\[\], ?]+\s+(?P<name>[A-Za-z_]\w*)\b"
    ),
    re.compile(r"^(?:public\s+)?const\s+val\s+(?P<name>[A-Za-z_]\w*)\b"),
)

_IDENT_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*\b")
_HUNK_NEW_START_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")

_CLI_FLAG_RE = re.compile(
    r"(?<![A-Za-z0-9_-])--[a-z][a-z0-9-]*[a-z0-9](?:=(?:true|false))?(?![A-Za-z0-9_-])"
)
_TEST_DIAGNOSTIC_LINE_RE = re.compile(
    r"\b(?:t\.(?:Fatal|Fatalf|Error|Errorf|Log|Logf)|pytest\.fail|self\.fail|assert\.Fail|fail\s*\()"
)
_TEST_DECL_LINE_RE = re.compile(
    r"^\s*(?:async\s+)?(?:def\s+test_|func\s+Test|t\.Run\s*\(|(?:it|test|describe)\s*\(|import\b|from\s+\S+\s+import\b|package\s+\w+)"
)
_ASSERTION_CONTEXT_RE = re.compile(
    r"(?:\bassert\w*|\bEqual\w*|\bContains\b|\bMatch\w*|\bexpect\s*\(|\btoBe\b|\btoEqual\b|\btoContain\b|\.Error\s*\(\)|strings\.Contains|strings\.EqualFold|==|!=|\s+in\s+)"
)
_VERSION_LITERAL_RE = re.compile(r"\bv\d+\.\d+(?:\.\d+)?(?:-[A-Za-z0-9._-]+)?\b")
_QUOTED_STRING_RE = re.compile(r'"((?:[^"\\]|\\.)*)"|\'((?:[^\'\\]|\\.)*)\'')
_FORMAT_TOKEN_RE = re.compile(r"(?:%[+\-# 0]*[svdqwfxXgGeEbpt%]|\{\d*\})")
_FILE_PATH_EXT_RE = re.compile(r"/[A-Za-z0-9._-]+\.[A-Za-z0-9]{1,8}\b")

_TEST_ASSERTION_RE = re.compile(
    r"(?:\bdef\s+test_\w+|\bassert(?:Equal|NotEqual|True|False|Raises|In|NotIn|IsNone|IsNotNone)?\b|"
    r"\b(?:it|test|expect)\s*\(|\bfunc\s+Test\w+|#\[test\]|@Test\b)"
)

_UNITTEST_IMPORT_RE = re.compile(r"\b(?:import\s+unittest|from\s+unittest\b)")
_TASK_NUM_RE = re.compile(r"^TASK-(\d+)-")
_TASK_MINED_SHA_RE = re.compile(r"^TASK-(\d+)-([0-9a-fA-F]{7,40})(?:-s\d+)?$")

DEFAULT_DIFFICULTY_MIX: tuple[int, int, int] = (30, 50, 20)
DIFFICULTY_TIERS: tuple[str, str, str] = ("Easy", "Medium", "Hard")
DIFFICULTY_TIMEOUT_SECONDS: dict[str, int] = {"Easy": 300, "Medium": 600, "Hard": 900}
DEFAULT_SLICE_TOOL: str = "antigravity"
DEFAULT_SLICE_MODEL: str = "gemini-4-neon-high"

_LANGUAGE_VERBOSITY_FACTOR: dict[str, float] = {
    "python": 1.0,
    "ruby": 1.0,
    "javascript": 1.0,
    "shell": 1.0,
    "php": 1.0,
    "go": 1.3,
    "typescript": 1.3,
    "rust": 1.3,
    "java": 1.3,
    "kotlin": 1.3,
    "cpp": 1.3,
    "csharp": 1.3,
    "scala": 1.3,
    "swift": 1.3,
}


def _is_non_bool_int(val: Any) -> bool:
    return not isinstance(val, bool) and isinstance(val, int)


def parse_difficulty_mix(raw: str) -> tuple[int, int, int]:
    """Parse comma-separated 'Easy,Medium,Hard' percentage mix summing to 100."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(
            "--difficulty-mix must be three comma-separated non-negative integers summing to 100 (e.g. '30,50,20')."
        )
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) != 3 or any(not p or not re.fullmatch(r"[+-]?[0-9]+", p) for p in parts):
        raise ValueError(
            f"Invalid --difficulty-mix {raw!r}; expected three integers summing to 100 (e.g. '30,50,20')."
        )
    vals = tuple(int(p) for p in parts)
    if any(v < 0 for v in vals) or sum(vals) != 100:
        raise ValueError(
            f"Invalid --difficulty-mix {raw!r}; percentages must be >= 0 and sum to 100."
        )
    return vals  # type: ignore[return-value]


@dataclass(frozen=True)
class MineConfig:
    """Configuration options controlling representative task mining."""

    max_tasks: int = 10
    max_commits: int = 500
    rev_range: str | None = None
    since: str | None = None
    until: str | None = None
    history_mode: str = "auto"
    strategy: str = "balanced"
    min_src_lines: int = 5
    max_src_lines: int = 250
    max_src_files: int = 6
    max_hunks: int = 24
    min_test_added_lines: int = 1
    max_test_added_lines: int = 1000
    difficulty_mix: tuple[int, int, int] | None = DEFAULT_DIFFICULTY_MIX
    slice_on_shortfall: bool = True
    slice_tool: str = DEFAULT_SLICE_TOOL
    slice_model: str = DEFAULT_SLICE_MODEL
    slice_command_template: str | None = None
    slice_timeout_seconds: int = 180
    slice_max_attempts: int = 2
    slice_max_parents: int = 3
    prompt_hints: str = "dir"
    include_paths: tuple[str, ...] = ()
    exclude_paths: tuple[str, ...] = ()
    languages: tuple[str, ...] = ()
    allow_mixed_stacks: bool = False
    allow_manifest_changes: bool = False
    include_noise_commits: bool = False
    auto_test_cmd: bool = False
    verify: bool = False
    verify_cmd: tuple[str, ...] | None = None
    verify_timeout: int = 120
    dry_run: bool = False
    overwrite: bool = False
    require_ready: bool = False


@dataclass(frozen=True)
class MinedCandidateSummary:
    """Structured diagnostic summary for a selected benchmark task."""

    task_id: str
    commit_sha: str
    category: str
    difficulty: str
    src_files_count: int
    src_lines: int
    test_added_lines: int
    verified: bool
    warnings: tuple[str, ...]
    meta: dict[str, Any]
    prompt_quality: str = "ready"
    prompt_gaps: tuple[str, ...] = ()
    effort_score: int = 0
    effective_src_lines: int = 0
    recommended_timeout_seconds: int = 600
    task_origin: str = "commit"
    parent_commit: str | None = None
    slicer_model: str | None = None


@dataclass
class MiningSummary:
    """End-to-end summary returned by GitTaskMiner.mine_tasks_with_summary()."""

    scanned_commits: int
    candidates_passed_static: int
    selected_tasks: list[TaskSpec]
    selected_summaries: list[MinedCandidateSummary]
    rejection_counts: dict[str, int] = field(
        default_factory=lambda: {k: 0 for k in REJECTION_REASON_KEYS}
    )
    difficulty_quotas: dict[str, int] | None = None
    difficulty_shortfalls: dict[str, int] = field(default_factory=dict)
    sliced_task_count: int = 0
    slicer_warnings: list[str] = field(default_factory=list)


@dataclass
class _CandidateRecord:
    commit_sha: str
    parent_sha: str
    commit_ts: int
    scan_order: int
    subject: str
    stripped_body: str
    src_files: list[str]
    test_code_files: list[str]
    test_support_files: list[str]
    file_statuses: dict[str, str]
    src_diff: str
    test_diff: str
    test_code_diff: str
    src_lines: int
    test_added_lines: int
    noise_file_count: int
    category: str
    difficulty: str
    prompt_text: str
    warnings: list[str]
    quality_score: int = 0
    effort_score: int = 0
    effective_src_lines: int = 0
    recommended_timeout_seconds: int = 600
    verified: bool = False
    test_cmd: list[str] | None = None
    prompt_quality: str = "ready"
    prompt_gaps: list[str] = field(default_factory=list)
    prompt_source: str = "mined"
    prompt_synthesizer: str | None = None
    task_origin: str = "commit"
    parent_commit: str | None = None
    slicer_model: str | None = None
    slice_index: int | None = None


@dataclass(frozen=True)
class _SliceableParent:
    commit_sha: str
    commit_ts: int
    scan_order: int
    quality_score: int
    test_code_files: tuple[str, ...]
    file_statuses: dict[str, str]


def validate_mine_config(config: MineConfig, repo_path: Path) -> None:
    """Validate MineConfig bounds, enums, ref safety, and target Git repository."""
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

    if not _is_non_bool_int(config.max_tasks) or config.max_tasks < 1:
        raise ValueError("--max-tasks must be >= 1.")
    if not _is_non_bool_int(config.max_commits) or config.max_commits < 1:
        raise ValueError("--max-commits must be >= 1.")
    if not _is_non_bool_int(config.min_src_lines) or config.min_src_lines < 1:
        raise ValueError("--min-lines must be >= 1.")
    if not _is_non_bool_int(config.max_src_lines) or config.max_src_lines < config.min_src_lines:
        raise ValueError("--max-lines must be >= --min-lines.")
    if not _is_non_bool_int(config.max_src_files) or config.max_src_files < 1:
        raise ValueError("--max-files must be >= 1.")
    if not _is_non_bool_int(config.max_hunks) or config.max_hunks < 1:
        raise ValueError("--max-hunks must be >= 1.")
    if not _is_non_bool_int(config.min_test_added_lines) or config.min_test_added_lines < 1:
        raise ValueError("--min-test-lines must be >= 1.")
    if (
        not _is_non_bool_int(config.max_test_added_lines)
        or config.max_test_added_lines < config.min_test_added_lines
    ):
        raise ValueError("--max-test-lines must be >= --min-test-lines.")
    if not _is_non_bool_int(config.verify_timeout) or config.verify_timeout < 1:
        raise ValueError("--verify-timeout must be >= 1.")

    if config.difficulty_mix is not None:
        if (
            not isinstance(config.difficulty_mix, tuple)
            or len(config.difficulty_mix) != 3
            or any(not _is_non_bool_int(v) or v < 0 for v in config.difficulty_mix)
            or sum(config.difficulty_mix) != 100
        ):
            raise ValueError(
                "--difficulty-mix must contain three non-negative integers summing to 100."
            )

    if not _is_non_bool_int(config.slice_timeout_seconds) or not (
        1 <= config.slice_timeout_seconds <= 86400
    ):
        raise ValueError("--slice-timeout must be an integer between 1 and 86400.")
    if not _is_non_bool_int(config.slice_max_attempts) or not (1 <= config.slice_max_attempts <= 5):
        raise ValueError("--slice-max-attempts must be an integer between 1 and 5.")
    if not _is_non_bool_int(config.slice_max_parents) or config.slice_max_parents < 1:
        raise ValueError("--slice-max-parents must be >= 1.")

    if config.slice_on_shortfall:
        if not isinstance(config.slice_model, str) or not config.slice_model.strip():
            raise ValueError("--slice-model must be a non-empty string when slicing is enabled.")
        from swe_ai_bench.adapters import create_adapter

        create_adapter(
            MatrixEntry(
                tool=config.slice_tool,
                model=config.slice_model,
                command_template=config.slice_command_template,
            )
        )

    if config.history_mode not in {"auto", "commits", "merges"}:
        raise ValueError(
            f"Invalid history_mode {config.history_mode!r}; expected one of auto, commits, merges."
        )
    if config.strategy not in {"balanced", "recent"}:
        raise ValueError(
            f"Invalid strategy {config.strategy!r}; expected one of balanced, recent."
        )
    if config.prompt_hints not in {"dir", "none", "files"}:
        raise ValueError(
            f"Invalid prompt_hints {config.prompt_hints!r}; expected one of dir, none, files."
        )

    if config.rev_range is not None:
        ref = config.rev_range.strip()
        if (
            not ref
            or ref.startswith("-")
            or any(ch.isspace() for ch in ref)
            or "\x00" in ref
        ):
            raise ValueError(
                f"Invalid --rev-range {config.rev_range!r}: must be a single non-option ref or range."
            )

    if config.since is not None:
        if not config.since.strip() or "\x00" in config.since:
            raise ValueError(f"Invalid --since value: {config.since!r}")
    if config.until is not None:
        if not config.until.strip() or "\x00" in config.until:
            raise ValueError(f"Invalid --until value: {config.until!r}")

    if config.verify_cmd is not None:
        if len(config.verify_cmd) == 0 or any(not tok.strip() for tok in config.verify_cmd):
            raise ValueError("--verify-cmd must be a non-empty command.")

    for lang in config.languages:
        norm_lang = lang.strip().lower()
        if norm_lang not in VALID_LANGUAGES:
            raise ValueError(
                f"Unsupported language {lang!r}; valid languages: {', '.join(sorted(VALID_LANGUAGES))}"
            )


def _language_for_path(file_path: str) -> str | None:
    suffix = Path(file_path).suffix.lower()
    return _SOURCE_EXT_TO_LANG.get(suffix)


def _runtime_stack_for_path(file_path: str) -> str | None:
    lang = _language_for_path(file_path)
    if lang in ("typescript", "javascript"):
        return "js_ts"
    return lang


def _matches_repo_glob(path: str, pattern: str) -> bool:
    """Match a repo-relative path against a repo-root-anchored glob or directory prefix."""
    norm_path = path.replace("\\", "/")
    while norm_path.startswith("./"):
        norm_path = norm_path[2:]
    norm_pat = pattern.replace("\\", "/")
    while norm_pat.startswith("./"):
        norm_pat = norm_pat[2:]
    if not norm_pat:
        return False
    if norm_pat.endswith("/**") or norm_pat.endswith("/"):
        prefix = norm_pat.rstrip("/*")
        if not prefix:
            return True
        return norm_path == prefix or norm_path.startswith(prefix + "/")
    return fnmatch.fnmatchcase(norm_path, norm_pat)


def classify_changed_path(file_path: str) -> str:
    """Classify a repo-relative path via the ordered 7-step decision tree."""
    norm = file_path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return "non_code_noise"
    basename = parts[-1]
    parts_lower = [p.lower() for p in parts]
    dirs_lower = parts_lower[:-1]
    base_lower = parts_lower[-1]
    norm_lower = "/".join(parts_lower)
    ext_lower = Path(base_lower).suffix

    # Step 1: Non-code directories
    if any(seg in _NOISE_DIRS for seg in dirs_lower):
        return "non_code_noise"

    in_test_dir = (
        any(seg in _TEST_DIRS or seg.endswith(".tests") for seg in dirs_lower)
        or f"/{norm_lower}".find("/src/test/") != -1
    )

    # Step 2: Executable test code
    if ext_lower in _SOURCE_EXT_TO_LANG:
        is_test_name = (
            base_lower == "conftest.py"
            or (base_lower.startswith("test_") and ext_lower in {".py", ".c", ".cc", ".cpp"})
            or base_lower.endswith(_LOWER_TEST_SUFFIXES)
            or basename.endswith(_CAMEL_TEST_SUFFIXES)
        )
        if in_test_dir or is_test_name:
            return "test_code"

    # Step 3: Test support fixtures vs test docs inside test directories
    if any(seg in _TEST_DIRS for seg in dirs_lower):
        if base_lower.startswith("readme") or ext_lower in _TEST_DOC_EXTENSIONS:
            return "non_code_noise"
        return "test_support"

    # Step 4: Dependency manifests outside test dirs
    if base_lower in _MANIFEST_BASENAMES or _MANIFEST_REQ_RE.match(base_lower):
        return "manifest"

    # Step 5: Known noise basenames & extensions
    if (
        base_lower in _NOISE_BASENAMES
        or ext_lower in _NOISE_EXTENSIONS
        or base_lower.endswith((".min.js", ".min.css"))
    ):
        return "non_code_noise"

    # Step 6: Production source code
    if ext_lower in _SOURCE_EXT_TO_LANG:
        return "source_code"

    # Step 7: Fallback
    return "non_code_noise"


def _is_test_path(file_path: str) -> bool:
    return classify_changed_path(file_path) == "test_code"


def _count_diff_changed_lines(diff_text: str) -> int:
    count = 0
    for line in diff_text.splitlines():
        if (line.startswith("+") and not line.startswith("+++")) or (
            line.startswith("-") and not line.startswith("---")
        ):
            count += 1
    return count


def _count_test_added_code_lines(diff_text: str) -> int:
    count = 0
    for line in diff_text.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            stripped = line[1:].strip()
            if not stripped:
                continue
            if stripped.startswith(("#", "//", "/*", "*", "*/")):
                continue
            count += 1
    return count


def _unquote_git_path(raw: str) -> str:
    val = raw.strip()
    if "\t" in val:
        val = val.split("\t", 1)[0].strip()
    if len(val) >= 2 and val.startswith('"') and val.endswith('"'):
        val = val[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return val


def _extract_files_from_diff(diff_text: str) -> list[str]:
    """Extract affected file paths strictly from diff headers (between 'diff --git ' and '@@ ')."""
    files: list[str] = []
    seen: set[str] = set()
    in_header = False
    cur_old: str | None = None
    cur_new: str | None = None

    def _flush() -> None:
        nonlocal cur_old, cur_new
        chosen = cur_new or cur_old
        if chosen and chosen not in seen:
            seen.add(chosen)
            files.append(chosen)
        cur_old = None
        cur_new = None

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            _flush()
            in_header = True
            continue
        if line.startswith("@@ "):
            in_header = False
            continue
        if not in_header:
            continue
        if line.startswith("--- "):
            raw = _unquote_git_path(line[4:])
            if raw != "/dev/null":
                cur_old = raw[2:] if raw.startswith("a/") else raw
        elif line.startswith("+++ "):
            raw = _unquote_git_path(line[4:])
            if raw != "/dev/null":
                cur_new = raw[2:] if raw.startswith("b/") else raw

    _flush()
    return files


def _count_diff_changed_lines_by_file(diff_text: str) -> dict[str, int]:
    """Count non-header '+' and '-' changed lines per file in a unified git diff."""
    counts: dict[str, int] = {}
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
                counts.setdefault(cur_file, 0)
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
        if (line.startswith("+") and not line.startswith("+++")) or (
            line.startswith("-") and not line.startswith("---")
        ):
            counts[cur_file] = counts.get(cur_file, 0) + 1
    return counts


def _strip_git_trailers(body: str) -> str:
    lines = body.splitlines()
    end = len(lines)
    while end > 0:
        stripped = lines[end - 1].strip()
        if not stripped or _TRAILER_LINE_RE.match(stripped):
            end -= 1
        else:
            break
    return "\n".join(lines[:end]).strip()


_VERIFICATION_STAT_RE = re.compile(
    r"(?i)\b\d+\s+(?:passed|failed|skipped|xfailed|xpassed|errors?)\b"
    r"|\bratchet\s+\d+\s*/\s*\d+\b"
    r"|\b(?:ruff|mypy|eslint|tsc|lint)\s+(?:is\s+)?clean\b"
)


def _strip_verification_stat_lines(body: str) -> str:
    """Drop author verification-stat lines (suite counts, ratchets, 'ruff clean') and collapse blank runs."""
    kept: list[str] = []
    for line in body.splitlines():
        if _VERIFICATION_STAT_RE.search(line):
            continue
        if not line.strip() and (not kept or not kept[-1].strip()):
            continue
        kept.append(line)
    return "\n".join(kept).strip()


def _truncate_signature_header(line: str) -> str:
    """Truncate a non-Python declaration at '{', ';', or top-level '=' (depth 0, excluding =>, ==, !=, <=, >=)."""
    depth = 0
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
        if ch == "(":
            depth += 1
            continue
        if ch == ")" and depth > 0:
            depth -= 1
            continue
        if depth == 0:
            if ch in ("{", ";"):
                return line[:i].strip()
            if ch == "=":
                prev_ch = line[i - 1] if i > 0 else ""
                next_ch = line[i + 1] if i + 1 < n else ""
                if prev_ch not in ("=", "!", "<", ">") and next_ch not in (">", "="):
                    return line[:i].strip()
    return line.strip()


def _git_show_file(repo_path: Path, commit_sha: str, file_path: str, git_env: dict[str, str]) -> str | None:
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "show", f"{commit_sha}:{file_path}"],
        cwd=repo_path,
        env=git_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        return None
    return proc.stdout


def _format_py_func_sig(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    args_str = ast.unparse(node.args)
    ret_str = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
    return f"{prefix} {node.name}({args_str}){ret_str}"


_PY_SIG_ARGS_RE = re.compile(r"\bdef\s+[A-Za-z_]\w*\((?P<args>.*)\)")


def _py_signature_fully_mentioned(sig: str, name: str, mentioned_idents: set[str]) -> bool:
    """True when the symbol name and every parameter name (excluding self/cls) appear in the commit text."""
    if name not in mentioned_idents:
        return False
    m = _PY_SIG_ARGS_RE.search(sig)
    if not m:
        return True
    try:
        args_node = ast.parse(f"def _f({m.group('args')}): pass").body[0]
    except SyntaxError:
        return False
    if not isinstance(args_node, ast.FunctionDef):
        return False
    a = args_node.args
    params = [arg.arg for arg in (*a.posonlyargs, *a.args, *a.kwonlyargs)]
    if a.vararg is not None:
        params.append(a.vararg.arg)
    if a.kwarg is not None:
        params.append(a.kwarg.arg)
    return all(p in mentioned_idents for p in params if p not in ("self", "cls"))


def _derive_tip_ref(rev_range: str | None) -> str:
    """Return the upper ref from a revision range (or 'HEAD' when unset/open-ended)."""
    if not rev_range:
        return "HEAD"
    trimmed = rev_range.strip()
    if not trimmed:
        return "HEAD"
    if ".." in trimmed:
        rhs = trimmed.rsplit("..", 1)[1].strip()
        return rhs if rhs else "HEAD"
    return trimmed


def _normalize_commit_headline(text: str) -> str:
    """Normalize a commit subject or merge headline for duplicate detection."""
    collapsed = " ".join(text.split()).strip().lower()
    no_punct = collapsed.rstrip(".,:;!?").strip()
    no_pr = re.sub(r"\s*\(#\d+\)\s*$", "", no_punct)
    return no_pr.rstrip(".,:;!?").strip()


def _harvest_enclosing_merge_body(
    repo_path: Path,
    commit_sha: str,
    git_env: dict[str, str],
    tip_ref: str = "HEAD",
    commit_subject: str = "",
) -> str:
    """Harvest cleaned PR/merge description for the earliest enclosing non-first-parent merge of commit_sha."""
    try:
        anc_proc = subprocess.run(
            [
                "git",
                "-c",
                "core.quotepath=false",
                "rev-list",
                "--ancestry-path",
                "--merges",
                f"{commit_sha}..{tip_ref}",
            ],
            cwd=repo_path,
            env=git_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if anc_proc.returncode != 0:
            return ""

        fp_proc = subprocess.run(
            [
                "git",
                "-c",
                "core.quotepath=false",
                "rev-list",
                "--first-parent",
                "--merges",
                f"{commit_sha}..{tip_ref}",
            ],
            cwd=repo_path,
            env=git_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if fp_proc.returncode != 0:
            return ""

        ancestry = [ln.strip() for ln in anc_proc.stdout.splitlines() if ln.strip()]
        fp_set = {ln.strip() for ln in fp_proc.stdout.splitlines() if ln.strip()}
        common = [m for m in ancestry if m in fp_set]
        if not common:
            return ""

        m_sha = common[-1]
        is_anc = subprocess.run(
            [
                "git",
                "-c",
                "core.quotepath=false",
                "merge-base",
                "--is-ancestor",
                commit_sha,
                f"{m_sha}^1",
            ],
            cwd=repo_path,
            env=git_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if is_anc.returncode != 1:
            return ""

        body_proc = subprocess.run(
            ["git", "-c", "core.quotepath=false", "log", "-1", "--format=%b", m_sha],
            cwd=repo_path,
            env=git_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if body_proc.returncode != 0:
            return ""
    except (subprocess.SubprocessError, OSError):
        return ""

    kept_lines = [
        ln
        for ln in body_proc.stdout.splitlines()
        if not _MERGE_BOILERPLATE_LINE_RE.match(ln.strip())
    ]
    cleaned = _strip_verification_stat_lines(_strip_git_trailers("\n".join(kept_lines)))
    if not cleaned:
        return ""
    if commit_subject and _normalize_commit_headline(cleaned) == _normalize_commit_headline(commit_subject):
        return ""
    return cleaned


def _strip_inline_slash_comment(line: str) -> str:
    """Strip trailing '//' comment outside quoted/backtick string literals."""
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


def _extract_balanced_parens(text: str, open_idx: int) -> tuple[str, int] | None:
    """Scan balanced (...) starting at open_idx, respecting single/double/backtick quotes."""
    if open_idx < 0 or open_idx >= len(text) or text[open_idx] != "(":
        return None
    depth = 0
    in_quote: str | None = None
    escaped = False
    for i in range(open_idx, len(text)):
        ch = text[i]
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
            if depth == 0:
                return text[open_idx + 1 : i], i
    return None


def _strip_nested_parens(text: str) -> str:
    """Remove nested balanced (...) sub-expressions inside a parameter list."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] == "(":
            res = _extract_balanced_parens(text, i)
            if res is not None:
                _, close_idx = res
                out.append(" ")
                i = close_idx + 1
                continue
        out.append(text[i])
        i += 1
    return "".join(out)


def _skip_optional_generics(text: str, idx: int) -> int:
    n = len(text)
    while idx < n and text[idx].isspace():
        idx += 1
    if idx < n and text[idx] in ("<", "["):
        open_ch = text[idx]
        close_ch = ">" if open_ch == "<" else "]"
        depth = 0
        for i in range(idx, n):
            if text[i] == open_ch:
                depth += 1
            elif text[i] == close_ch:
                depth -= 1
                if depth == 0:
                    idx = i + 1
                    break
        while idx < n and text[idx].isspace():
            idx += 1
    return idx


def _non_py_signature_fully_mentioned(
    sig: str,
    name: str,
    commit_text: str,
    mentioned_idents: set[str],
    enclosing_type: str | None = None,
) -> bool:
    """True when a non-Python public contract is sufficiently described in commit_text."""
    if name not in mentioned_idents:
        return False
    if enclosing_type is not None:
        return enclosing_type in mentioned_idents and name in mentioned_idents

    search_start = 0
    m_go_recv = re.match(r"^func\s+\(", sig)
    if m_go_recv:
        recv_res = _extract_balanced_parens(sig, m_go_recv.end() - 1)
        if recv_res is not None:
            search_start = recv_res[1] + 1

    m_name = re.search(rf"\b{re.escape(name)}\b", sig[search_start:])
    if m_name is not None:
        after_gen = _skip_optional_generics(sig, search_start + m_name.end())
        if after_gen < len(sig) and sig[after_gen] == "(":
            paren_res = _extract_balanced_parens(sig, after_gen)
            if paren_res is None:
                return False
            stripped_params = _strip_nested_parens(paren_res[0])
            param_idents = [
                tok
                for tok in _IDENT_RE.findall(stripped_params)
                if tok not in _NON_PY_IGNORED_PARAM_TOKENS
            ]
            if param_idents:
                return all(p in mentioned_idents for p in param_idents)
            return f"{name}(" in commit_text

    return True


def _format_concise_doc(raw_comment: str) -> str:
    """Extract a concise single-sentence doc-comment (<= 140 chars), stripping prefixes and directives."""
    if not raw_comment:
        return ""
    kept: list[str] = []
    for raw_line in raw_comment.splitlines():
        line = raw_line.strip()
        if not line:
            if kept:
                break
            continue
        if line.startswith("///"):
            line = line[3:]
        elif line.startswith("//!"):
            line = line[3:]
        elif line.startswith("//"):
            line = line[2:]
        elif line.startswith("/**"):
            line = line[3:]
        elif line.startswith("/*"):
            line = line[2:]
        elif line.startswith("#"):
            line = line[1:]
        elif line.startswith("*/"):
            line = line[2:]
        elif line.startswith("*"):
            line = line[1:]
        if line.endswith("*/"):
            line = line[:-2]
        line = line.strip()
        if not line:
            if kept:
                break
            continue
        if _DOC_DIRECTIVE_RE.match(line):
            continue
        kept.append(line)

    text = " ".join(" ".join(kept).split())
    if not text:
        return ""
    dot_idx = text.find(". ")
    if dot_idx != -1:
        text = text[: dot_idx + 1]
    if len(text) > _DOC_COMMENT_MAX_LEN:
        text = text[: _DOC_COMMENT_MAX_LEN - 3] + "..."
    return text


def _extract_leading_doc_comment(file_lines: list[str], line_idx: int, lang: str) -> str:
    """Collect immediately preceding contiguous comment lines (zero blank lines) and format concisely."""
    if line_idx <= 0 or line_idx >= len(file_lines):
        return ""
    collected: list[str] = []
    in_block_comment = False
    j = line_idx - 1
    while j >= 0:
        stripped = file_lines[j].strip()
        if not stripped:
            break
        if in_block_comment:
            collected.append(stripped)
            if "/*" in stripped:
                in_block_comment = False
            j -= 1
            continue
        if stripped.startswith(("//", "///")):
            collected.append(stripped)
            j -= 1
            continue
        if stripped.endswith("*/"):
            collected.append(stripped)
            if "/*" not in stripped:
                in_block_comment = True
            j -= 1
            continue
        if not collected and lang == "rust" and stripped.startswith("#["):
            j -= 1
            continue
        if not collected and lang in ("java", "kotlin", "csharp") and stripped.startswith("@"):
            j -= 1
            continue
        break
    if not collected:
        return ""
    collected.reverse()
    return _format_concise_doc("\n".join(collected))


def _update_block_depths(
    line: str,
    brace_depth: int,
    paren_depth: int,
    in_block_comment: bool,
) -> tuple[int, int, bool]:
    """Update brace/paren depth and block-comment state across a non-Python source line."""
    in_quote: str | None = None
    escaped = False
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if in_block_comment:
            if ch == "*" and i + 1 < n and line[i + 1] == "/":
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue
        if in_quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch == "/" and i + 1 < n:
            if line[i + 1] == "/":
                break
            if line[i + 1] == "*":
                in_block_comment = True
                i += 2
                continue
        if ch in ('"', "'", "`"):
            in_quote = ch
            i += 1
            continue
        if ch == "{":
            brace_depth += 1
        elif ch == "}" and brace_depth > 0:
            brace_depth -= 1
        elif ch == "(":
            paren_depth += 1
        elif ch == ")" and paren_depth > 0:
            paren_depth -= 1
        i += 1
    return brace_depth, paren_depth, in_block_comment


_GO_GROUP_BLOCK_RE = re.compile(r"^(const|var)\s*\(")
_GO_STRUCT_BLOCK_RE = re.compile(r"^type\s+([A-Z]\w*)(?:\[[^\]]*\])?\s+struct\s*\{")
_TS_OBJ_BLOCK_RE = re.compile(
    r"^export\s+(?:default\s+)?(?:interface|type)\s+([A-Za-z_]\w*)(?:<[^>]*>)?(?:\s+extends\s+[^{]+)?\s*(?:=\s*)?\{"
)
_RUST_STRUCT_BLOCK_RE = re.compile(
    r"^pub(?:\([^)]+\))?\s+struct\s+([A-Za-z_]\w*)(?:<[^>]*>)?\s*(?:where\s+[^{]+)?\{"
)


def _index_non_py_enclosing_blocks(
    file_lines: list[str],
    lang: str,
) -> dict[int, tuple[str, str]]:
    """Map 0-based line indices to top-level enclosing block (kind, block_name) for Go/TS/JS/Rust."""
    if lang not in ("go", "typescript", "javascript", "rust"):
        return {}
    enclosing: dict[int, tuple[str, str]] = {}
    brace_depth = 0
    paren_depth = 0
    in_block_comment = False
    active_kind: str | None = None
    active_name = ""
    active_open_depth = 0

    for idx, raw_line in enumerate(file_lines):
        code = _strip_inline_slash_comment(raw_line).strip() if not in_block_comment else ""
        if active_kind is not None:
            if active_kind in ("const", "var") and paren_depth == active_open_depth and brace_depth == 0:
                if not code.startswith(")"):
                    enclosing[idx] = (active_kind, "")
            elif active_kind in ("struct", "interface", "rust_struct") and brace_depth == active_open_depth:
                if not code.startswith("}"):
                    enclosing[idx] = (active_kind, active_name)

        pending: tuple[str, str] | None = None
        if not in_block_comment and brace_depth == 0 and paren_depth == 0 and code:
            if lang == "go":
                m_grp = _GO_GROUP_BLOCK_RE.match(code)
                if m_grp:
                    pending = (m_grp.group(1), "")
                else:
                    m_st = _GO_STRUCT_BLOCK_RE.match(code)
                    if m_st:
                        pending = ("struct", m_st.group(1))
            elif lang in ("typescript", "javascript"):
                m_ts = _TS_OBJ_BLOCK_RE.match(code)
                if m_ts:
                    pending = ("interface", m_ts.group(1))
            elif lang == "rust":
                m_rs = _RUST_STRUCT_BLOCK_RE.match(code)
                if m_rs:
                    pending = ("rust_struct", m_rs.group(1))

        brace_depth, paren_depth, in_block_comment = _update_block_depths(
            raw_line, brace_depth, paren_depth, in_block_comment
        )

        if pending is not None:
            p_kind, p_name = pending
            if p_kind in ("const", "var") and paren_depth > 0:
                active_kind, active_name, active_open_depth = p_kind, p_name, paren_depth
            elif p_kind in ("struct", "interface", "rust_struct") and brace_depth > 0:
                active_kind, active_name, active_open_depth = p_kind, p_name, brace_depth

        if active_kind in ("const", "var") and paren_depth < active_open_depth:
            active_kind = None
            active_name = ""
        elif active_kind in ("struct", "interface", "rust_struct") and brace_depth < active_open_depth:
            active_kind = None
            active_name = ""

    return enclosing


def _collect_py_public_symbols(
    source_text: str,
) -> tuple[dict[str, tuple[str, str]], dict[tuple[str, str], tuple[str, str]]]:
    """Return (top_level, class_members) mapping Python public symbols to (signature, concise_doc)."""
    tree = ast.parse(source_text)
    top_level: dict[str, tuple[str, str]] = {}
    class_members: dict[tuple[str, str], tuple[str, str]] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not node.name.startswith("_"):
                doc = _format_concise_doc(ast.get_docstring(node) or "")
                top_level[node.name] = (_format_py_func_sig(node), doc)
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and _PY_ALL_CAPS_RE.match(node.target.id):
                top_level[node.target.id] = (
                    f"{node.target.id}: {ast.unparse(node.annotation)}",
                    "",
                )
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and _PY_ALL_CAPS_RE.match(target.id):
                    top_level[target.id] = (target.id, "")
        elif isinstance(node, ast.ClassDef):
            if not node.name.startswith("_"):
                bases = ", ".join(ast.unparse(b) for b in node.bases)
                cls_sig = f"class {node.name}({bases})" if bases else f"class {node.name}"
                cls_doc = _format_concise_doc(ast.get_docstring(node) or "")
                top_level[node.name] = (cls_sig, cls_doc)
                base_names: set[str] = set()
                for b in node.bases:
                    if isinstance(b, ast.Name):
                        base_names.add(b.id)
                    elif isinstance(b, ast.Attribute):
                        base_names.add(b.attr)
                is_enum = bool(base_names & _PY_ENUM_BASES)
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if not item.name.startswith("_"):
                            m_doc = _format_concise_doc(ast.get_docstring(item) or "")
                            class_members[(node.name, item.name)] = (
                                f"class {node.name}: {_format_py_func_sig(item)}",
                                m_doc,
                            )
                    elif isinstance(item, ast.AnnAssign):
                        if isinstance(item.target, ast.Name) and not item.target.id.startswith("_"):
                            class_members[(node.name, item.target.id)] = (
                                f"class {node.name}: {item.target.id}: {ast.unparse(item.annotation)}",
                                "",
                            )
                    elif is_enum and isinstance(item, ast.Assign):
                        for target in item.targets:
                            if isinstance(target, ast.Name) and not target.id.startswith("_"):
                                class_members[(node.name, target.id)] = (
                                    f"class {node.name}: {target.id}",
                                    "",
                                )
    return top_level, class_members


def _has_binary_or_missing_hunks(diff_text: str) -> bool:
    """Return True if a unified diff has binary header markers or lacks any '@@ ' hunk header line."""
    has_hunk = False
    for line in diff_text.splitlines():
        if line.startswith(("Binary files ", "GIT binary patch")):
            return True
        if line.startswith("@@ "):
            has_hunk = True
    return not has_hunk


_GO_BLOCK_CONST_RE = re.compile(r"^(?P<name>[A-Z]\w*)(?:\s+.+)?$")
_GO_STRUCT_FIELD_RE = re.compile(r"^(?P<name>[A-Z]\w*)\s+(?P<rest>.+)$")
_TS_PROP_RE = re.compile(r"^(?:readonly\s+)?(?P<name>[A-Za-z_]\w*)\??\s*:\s*(?P<type>.+)$")
_RUST_FIELD_RE = re.compile(r"^pub(?:\([^)]+\))?\s+(?P<name>[A-Za-z_]\w*)\s*:\s*(?P<type>.+)$")


def _extract_expected_interfaces_with_docs(
    repo_path: Path,
    parent_sha: str,
    commit_sha: str,
    src_files: list[str],
    src_diff: str,
    test_code_diff: str,
    commit_text: str,
    git_env: dict[str, str],
) -> list[tuple[str, str]]:
    """Extract newly added public contracts (sig, concise_doc) referenced in tests and omitted from commit_text."""
    test_added_lines = [
        ln[1:] for ln in test_code_diff.splitlines() if ln.startswith("+") and not ln.startswith("+++")
    ]
    test_idents = set(_IDENT_RE.findall("\n".join(test_added_lines)))
    if not test_idents:
        return []
    mentioned_idents = set(_IDENT_RE.findall(commit_text))

    entries: list[tuple[str, str]] = []
    seen_sigs: set[str] = set()

    def _add(sig: str, doc: str = "") -> None:
        if sig and sig not in seen_sigs and len(entries) < _EXPECTED_INTERFACE_CAP:
            seen_sigs.add(sig)
            entries.append((sig, doc))

    # 1. Python files via AST comparison
    for path in src_files:
        if _language_for_path(path) != "python":
            continue
        try:
            new_src = _git_show_file(repo_path, commit_sha, path, git_env)
            if new_src is None:
                continue
            old_src = _git_show_file(repo_path, parent_sha, path, git_env) or ""
            new_top, new_members = _collect_py_public_symbols(new_src)
            old_top, old_members = _collect_py_public_symbols(old_src) if old_src else ({}, {})
        except (subprocess.SubprocessError, OSError, SyntaxError, ValueError):
            continue
        for name, (sig, doc) in new_top.items():
            if (
                name not in old_top
                and name in test_idents
                and not _py_signature_fully_mentioned(sig, name, mentioned_idents)
            ):
                _add(sig, doc)
        for (cls_name, member_name), (sig, doc) in new_members.items():
            if (cls_name, member_name) in old_members or member_name not in test_idents:
                continue
            if _PY_SIG_ARGS_RE.search(sig):
                if cls_name in old_top and not _py_signature_fully_mentioned(sig, member_name, mentioned_idents):
                    _add(sig, doc)
            else:
                if not (cls_name in mentioned_idents and member_name in mentioned_idents):
                    _add(sig, doc)

    # 2. Non-Python files via diff scan enriched with git-show enclosing block context & doc-comments
    has_non_py = any(_language_for_path(p) not in (None, "python") for p in src_files)
    if has_non_py and len(entries) < _EXPECTED_INTERFACE_CAP:
        file_lines_cache: dict[str, list[str] | None] = {}
        enclosing_cache: dict[str, dict[int, tuple[str, str]]] = {}

        def _get_file_ctx(rel_path: str, lang: str) -> tuple[list[str] | None, dict[int, tuple[str, str]]]:
            if rel_path not in file_lines_cache:
                try:
                    raw_text = _git_show_file(repo_path, commit_sha, rel_path, git_env)
                except (subprocess.SubprocessError, OSError):
                    raw_text = None
                if raw_text is None:
                    file_lines_cache[rel_path] = None
                    enclosing_cache[rel_path] = {}
                else:
                    lines_list = raw_text.splitlines()
                    file_lines_cache[rel_path] = lines_list
                    enclosing_cache[rel_path] = _index_non_py_enclosing_blocks(lines_list, lang)
            return file_lines_cache[rel_path], enclosing_cache[rel_path]

        cur_file: str | None = None
        cur_lang: str | None = None
        in_header = False
        new_line_no = 0
        for line in src_diff.splitlines():
            if line.startswith("diff --git "):
                in_header = True
                cur_file = None
                cur_lang = None
                new_line_no = 0
                continue
            if line.startswith("@@ "):
                in_header = False
                m_hunk = _HUNK_NEW_START_RE.match(line)
                new_line_no = int(m_hunk.group(1)) if m_hunk else 0
                continue
            if in_header and line.startswith("+++ "):
                raw = _unquote_git_path(line[4:])
                if raw != "/dev/null":
                    cur_file = raw[2:] if raw.startswith("b/") else raw
                    cur_lang = _language_for_path(cur_file)
                continue
            if in_header:
                continue

            if line.startswith(" "):
                if new_line_no > 0:
                    new_line_no += 1
                continue
            if not (line.startswith("+") and not line.startswith("+++")):
                continue

            line_idx = new_line_no - 1 if new_line_no > 0 else -1
            if new_line_no > 0:
                new_line_no += 1

            if not cur_file or cur_lang in (None, "python"):
                continue

            raw_added = line[1:]
            is_unindented = raw_added == raw_added.lstrip(" \t")
            added = raw_added.strip()
            if not added or added.startswith(("//", "/*", "*", "*/")):
                continue

            file_lines, enclosing_map = _get_file_ctx(cur_file, cur_lang)
            cleaned_code = _strip_inline_slash_comment(added).strip()

            matched_top = False
            for pat in _NON_PY_DECL_PATTERNS:
                if pat is _GO_TYPE_CONST_VAR_PAT and cur_lang != "go":
                    continue
                if cur_lang == "go" and pat in (_GO_FUNC_PAT, _GO_TYPE_CONST_VAR_PAT) and not is_unindented:
                    continue
                m = pat.match(cleaned_code)
                if not m:
                    continue
                matched_top = True
                groups = m.groupdict()
                sym = groups.get("name") or groups.get("type_name") or groups.get("method_name")
                sig = _truncate_signature_header(cleaned_code)
                if (
                    sym
                    and sym in test_idents
                    and not _non_py_signature_fully_mentioned(sig, sym, commit_text, mentioned_idents)
                ):
                    doc = (
                        _extract_leading_doc_comment(file_lines, line_idx, cur_lang)
                        if file_lines is not None and line_idx >= 0
                        else ""
                    )
                    _add(sig, doc)
                break

            if matched_top or file_lines is None or line_idx < 0:
                continue

            block = enclosing_map.get(line_idx)
            if block is None:
                continue
            block_kind, block_name = block
            if block_kind in ("const", "var") and cur_lang == "go":
                header = _truncate_signature_header(cleaned_code)
                m_const = _GO_BLOCK_CONST_RE.match(header)
                if m_const:
                    sym = m_const.group("name")
                    sig = f"{block_kind} {header}"
                    if sym in test_idents and not _non_py_signature_fully_mentioned(
                        sig, sym, commit_text, mentioned_idents
                    ):
                        doc = _extract_leading_doc_comment(file_lines, line_idx, cur_lang)
                        _add(sig, doc)
            elif block_kind == "struct" and cur_lang == "go":
                header = _truncate_signature_header(cleaned_code)
                m_fld = _GO_STRUCT_FIELD_RE.match(header)
                if m_fld:
                    sym = m_fld.group("name")
                    sig = f"type {block_name} struct: {sym} {m_fld.group('rest').strip()}"
                    if sym in test_idents and not _non_py_signature_fully_mentioned(
                        sig, sym, commit_text, mentioned_idents, enclosing_type=block_name
                    ):
                        doc = _extract_leading_doc_comment(file_lines, line_idx, cur_lang)
                        _add(sig, doc)
            elif block_kind == "interface" and cur_lang in ("typescript", "javascript"):
                prop_clean = cleaned_code.rstrip(";,").strip()
                m_prop = _TS_PROP_RE.match(prop_clean)
                if m_prop and not m_prop.group("name").startswith("_"):
                    sym = m_prop.group("name")
                    sig = f"interface {block_name}: {prop_clean}"
                    if sym in test_idents and not _non_py_signature_fully_mentioned(
                        sig, sym, commit_text, mentioned_idents, enclosing_type=block_name
                    ):
                        doc = _extract_leading_doc_comment(file_lines, line_idx, cur_lang)
                        _add(sig, doc)
            elif block_kind == "rust_struct" and cur_lang == "rust":
                fld_clean = cleaned_code.rstrip(",").strip()
                m_rfld = _RUST_FIELD_RE.match(fld_clean)
                if m_rfld and not m_rfld.group("name").startswith("_"):
                    sym = m_rfld.group("name")
                    sig = f"pub struct {block_name}: {fld_clean}"
                    if sym in test_idents and not _non_py_signature_fully_mentioned(
                        sig, sym, commit_text, mentioned_idents, enclosing_type=block_name
                    ):
                        doc = _extract_leading_doc_comment(file_lines, line_idx, cur_lang)
                        _add(sig, doc)

    return entries


def _extract_expected_interfaces(
    repo_path: Path,
    parent_sha: str,
    commit_sha: str,
    src_files: list[str],
    src_diff: str,
    test_code_diff: str,
    commit_text: str,
    git_env: dict[str, str],
) -> list[str]:
    """Extract newly added public signatures referenced in test_code_diff and absent from commit_text."""
    return [
        sig
        for sig, _doc in _extract_expected_interfaces_with_docs(
            repo_path=repo_path,
            parent_sha=parent_sha,
            commit_sha=commit_sha,
            src_files=src_files,
            src_diff=src_diff,
            test_code_diff=test_code_diff,
            commit_text=commit_text,
            git_env=git_env,
        )
    ]


def _cli_flag_mentioned(flag: str, text: str) -> bool:
    """Return True when exact CLI flag token appears in text with non-flag boundaries."""
    return re.search(rf"(?<![A-Za-z0-9_-]){re.escape(flag)}(?![A-Za-z0-9_-])", text) is not None


def _extract_test_cli_flags(test_code_diff: str) -> list[str]:
    """Extract deduplicated long CLI flags referenced in added non-comment, non-diagnostic test lines."""
    flags: list[str] = []
    seen: set[str] = set()
    for line in test_code_diff.splitlines():
        if not (line.startswith("+") and not line.startswith("+++")):
            continue
        raw = line[1:]
        stripped = raw.strip()
        if not stripped or stripped.startswith(("#", "//", "/*", "*", "*/")):
            continue
        if _TEST_DIAGNOSTIC_LINE_RE.search(raw):
            continue
        for match in _CLI_FLAG_RE.findall(raw):
            if match not in seen:
                seen.add(match)
                flags.append(match)
                if len(flags) >= 10:
                    return flags
    return flags


def _extract_test_contract_literals(
    test_code_diff: str,
    src_diff: str | None = None,
) -> list[str]:
    """Extract deduplicated version literals and multi-word behavioral phrases from test assertion lines."""
    src_body: str | None = None
    src_body_lower: str | None = None
    if src_diff:
        src_body = "\n".join(
            ln[1:]
            for ln in src_diff.splitlines()
            if (ln.startswith("+") and not ln.startswith("+++")) or ln.startswith(" ")
        )
        src_body_lower = src_body.lower()

    literals: list[str] = []
    seen: set[str] = set()
    for line in test_code_diff.splitlines():
        if not (line.startswith("+") and not line.startswith("+++")):
            continue
        raw = line[1:]
        stripped = raw.strip()
        if not stripped or stripped.startswith(("#", "//", "/*", "*", "*/")):
            continue
        if _TEST_DECL_LINE_RE.search(raw) or _TEST_DIAGNOSTIC_LINE_RE.search(raw):
            continue
        if not _ASSERTION_CONTEXT_RE.search(raw):
            continue
        for m in _QUOTED_STRING_RE.finditer(raw):
            val = (m.group(1) if m.group(1) is not None else m.group(2)).strip()
            if not val or val in seen:
                continue
            low = val.lower()
            if (
                "http://" in low
                or "https://" in low
                or "./" in val
                or _FORMAT_TOKEN_RE.search(val)
                or _FILE_PATH_EXT_RE.search(val)
            ):
                continue

            is_version = bool(len(val) <= 80 and _VERSION_LITERAL_RE.fullmatch(val))
            is_phrase = False
            if not is_version and 6 <= len(val) <= 80:
                words = [
                    tok.strip("()[]{}.,;:!?\"'-")
                    for tok in val.split()
                ]
                alpha_words = [w for w in words if w.isalpha()]
                if len(alpha_words) >= 2 and any(len(w) >= 3 for w in alpha_words):
                    is_phrase = True

            if is_version or is_phrase:
                if src_body is not None:
                    if is_version:
                        if val not in src_body:
                            continue
                    else:
                        assert src_body_lower is not None
                        if low not in src_body_lower:
                            continue
                seen.add(val)
                literals.append(val)
                if len(literals) >= 15:
                    return literals
    return literals


def _assess_prompt_readiness(
    prompt_text: str,
    warnings: list[str],
    test_cli_flags: list[str],
    test_contract_literals: list[str],
) -> tuple[str, list[str]]:
    """Classify mined prompt readiness as 'ready' or 'needs_review' with up to 10 deterministic gaps."""
    gaps: list[str] = []
    if "sparse_commit_message" in warnings:
        gaps.append("sparse_commit_message: commit and enclosing merge have no descriptive body")
    for flag in test_cli_flags:
        if not _cli_flag_mentioned(flag, prompt_text):
            gaps.append(f"missing_cli_flag: {flag}")
    prompt_lower = prompt_text.lower()
    for lit in test_contract_literals:
        if _VERSION_LITERAL_RE.fullmatch(lit):
            missing = lit not in prompt_text
        else:
            missing = lit.lower() not in prompt_lower
        if missing:
            gaps.append(f"missing_test_literal: {lit}")
    capped = gaps[:10]
    if not capped:
        return "ready", []
    return "needs_review", capped


def assess_suite_readiness(tasks: list[TaskSpec]) -> list[tuple[str, list[str]]]:
    """Return (task_id, prompt_gaps) entries for every task marked prompt_quality == 'needs_review'."""
    return [
        (task.task_id, list(task.prompt_gaps))
        for task in tasks
        if task.prompt_quality == "needs_review"
    ]


def format_readiness_warning(
    needs_review: list[tuple[str, list[str]]],
    tasks_dir: Path | None = None,
) -> str:
    """Format an actionable readiness summary naming unready tasks, gaps, and refine-tasks command."""
    tasks_arg = str(tasks_dir) if tasks_dir is not None else ".evals/tasks"
    lines = [
        f"{len(needs_review)} task(s) have prompt_quality='needs_review' and may be underspecified:"
    ]
    for task_id, gaps in needs_review:
        gap_str = "; ".join(gaps) if gaps else "prompt_quality marked needs_review"
        lines.append(f"  - {task_id}: {gap_str}")
    lines.append(
        f"Run `swe-ai-bench refine-tasks --tasks-dir {tasks_arg} --only-needs-review` "
        "to synthesize clearer prompts before benchmarking."
    )
    return "\n".join(lines)


def _classify_category(
    subject: str,
    stripped_body: str,
    src_files: list[str],
    file_statuses: dict[str, str],
) -> str:
    if _CONV_BUGFIX_RE.match(subject):
        return "bugfix"
    if _CONV_FEATURE_RE.match(subject):
        return "feature"
    if _CONV_REFACTOR_RE.match(subject):
        return "refactor"

    combined = f"{subject} {stripped_body}"
    if _KW_BUGFIX_RE.search(combined):
        return "bugfix"
    if _KW_REFACTOR_RE.search(combined):
        return "refactor"
    added_src = sum(1 for p in src_files if file_statuses.get(p) == "A")
    deleted_src = sum(1 for p in src_files if file_statuses.get(p) == "D")
    if _KW_FEATURE_RE.search(combined) or added_src > deleted_src:
        return "feature"
    return "other"


def _grade_difficulty_and_effort(
    src_lines: int,
    src_files: list[str],
    src_diff: str,
) -> tuple[str, int, int, int]:
    """Return (difficulty, effort_score, effective_src_lines, recommended_timeout_seconds)."""
    n_files = len(src_files)
    if src_lines <= 0:
        return ("Easy", 0, 0, DIFFICULTY_TIMEOUT_SECONDS["Easy"])

    if src_diff.strip():
        per_file_lines = _count_diff_changed_lines_by_file(src_diff)
        hunk_count = sum(1 for ln in src_diff.splitlines() if ln.startswith("@@ "))
    else:
        per_file_lines = {}
        hunk_count = 1

    if per_file_lines:
        raw_effective = 0.0
        accounted = 0
        for p in src_files:
            flines = per_file_lines.get(p, 0)
            accounted += flines
            factor = _LANGUAGE_VERBOSITY_FACTOR.get(_language_for_path(p) or "", 1.0)
            raw_effective += flines / factor
        if accounted == 0:
            factors = [_LANGUAGE_VERBOSITY_FACTOR.get(_language_for_path(p) or "", 1.0) for p in src_files]
            mean_factor = (sum(factors) / len(factors)) if factors else 1.0
            raw_effective = src_lines / mean_factor
        effective_src_lines = max(1, round(raw_effective))
    else:
        factors = [_LANGUAGE_VERBOSITY_FACTOR.get(_language_for_path(p) or "", 1.0) for p in src_files]
        mean_factor = (sum(factors) / len(factors)) if factors else 1.0
        effective_src_lines = max(1, round(src_lines / mean_factor))

    distinct_dirs = len({str(Path(p).parent) for p in src_files}) if src_files else 1
    effort_score = int(
        round(
            min(
                100.0,
                (
                    0.45 * min(1.5, effective_src_lines / 120.0)
                    + 0.25 * min(1.5, max(0, n_files - 1) / 3.0)
                    + 0.20 * min(1.5, max(0, hunk_count - 1) / 13.0)
                    + 0.10 * min(1.5, max(0, distinct_dirs - 1) / 2.0)
                )
                * 100.0,
            )
        )
    )

    if effort_score <= 30 and effective_src_lines <= 45 and n_files <= 2 and hunk_count <= 5:
        difficulty = "Easy"
    elif effort_score <= 70 and effective_src_lines <= 120 and n_files <= 4 and hunk_count <= 14:
        difficulty = "Medium"
    else:
        difficulty = "Hard"

    return (
        difficulty,
        effort_score,
        effective_src_lines,
        DIFFICULTY_TIMEOUT_SECONDS[difficulty],
    )


def _grade_difficulty(src_lines: int, src_files: list[str], src_diff: str) -> str:
    difficulty, _score, _eff, _timeout = _grade_difficulty_and_effort(src_lines, src_files, src_diff)
    return difficulty


def compute_difficulty_quotas(
    max_tasks: int,
    strategy: str,
    difficulty_mix: tuple[int, int, int] | None,
) -> dict[str, int] | None:
    """Allocate per-tier quotas via Hamilton Largest Remainder when max_tasks > 3 and balanced."""
    if max_tasks <= 3 or strategy != "balanced" or difficulty_mix is None:
        return None
    pct_e, pct_m, pct_h = difficulty_mix
    raw = {
        "Easy": max_tasks * pct_e / 100.0,
        "Medium": max_tasks * pct_m / 100.0,
        "Hard": max_tasks * pct_h / 100.0,
    }
    allocated = {tier: math.floor(val) for tier, val in raw.items()}
    if pct_e == 0 and pct_m == 0:
        hard_cap = max_tasks
    else:
        hard_rem = raw["Hard"] - math.floor(raw["Hard"])
        hard_cap = min(max_tasks, math.floor(raw["Hard"]) + (1 if (pct_h > 0 and hard_rem >= 0.5) else 0))

    pct_map = {"Easy": pct_e, "Medium": pct_m, "Hard": pct_h}
    remaining = max_tasks - sum(allocated.values())
    tie_priority = {"Medium": 2, "Easy": 1, "Hard": 0}
    awarded: set[str] = set()
    while remaining > 0:
        eligible = [
            tier
            for tier in ("Medium", "Easy", "Hard")
            if tier not in awarded
            and pct_map[tier] > 0
            and not (tier == "Hard" and not (pct_e == 0 and pct_m == 0) and allocated["Hard"] >= hard_cap)
        ]
        if not eligible:
            eligible = [
                tier
                for tier in ("Medium", "Easy", "Hard")
                if not (tier == "Hard" and not (pct_e == 0 and pct_m == 0) and allocated["Hard"] >= hard_cap)
            ]
        if not eligible:
            eligible = ["Hard"]
        best_tier = max(
            eligible,
            key=lambda tier: (round(raw[tier] - math.floor(raw[tier]), 12), tie_priority[tier]),
        )
        allocated[best_tier] += 1
        awarded.add(best_tier)
        remaining -= 1
    return allocated


def _score_candidate(rec: _CandidateRecord) -> int:
    score = 50
    if len(rec.stripped_body) >= 40:
        score += 15
    if 10 <= rec.src_lines <= 150:
        score += 10
    if rec.test_added_lines >= 5 and _TEST_ASSERTION_RE.search(rec.test_code_diff):
        score += 10
    if rec.category != "other":
        score += 10
    if rec.noise_file_count == 0:
        score += 5
    if "sparse_commit_message" in rec.warnings:
        score -= 15
    if "interface_inferred_from_diff" in rec.warnings:
        score -= 10
    return score


def _select_candidates(
    candidates: list[_CandidateRecord],
    strategy: str,
) -> list[_CandidateRecord]:
    """Return all valid candidates ordered by the chosen strategy ('balanced' or 'recent')."""
    if strategy == "recent":
        return sorted(candidates, key=lambda c: (-c.commit_ts, c.scan_order))

    # 2-pass balanced selection:
    # Pass 1: round-robin across category buckets, preferring unseen difficulty/dir and disjoint src_files.
    bucket_order = ("bugfix", "feature", "refactor", "other")
    by_cat: dict[str, list[_CandidateRecord]] = {k: [] for k in bucket_order}
    for cand in candidates:
        by_cat.get(cand.category, by_cat["other"]).append(cand)

    selected: list[_CandidateRecord] = []
    used_shas: set[str] = set()
    used_src_files: set[str] = set()
    seen_difficulties: set[str] = set()
    seen_dirs: set[str] = set()

    while True:
        picked_in_round = False
        for cat in bucket_order:
            pool = [
                c
                for c in by_cat[cat]
                if c.commit_sha not in used_shas
                and set(c.src_files).isdisjoint(used_src_files)
            ]
            if not pool:
                continue
            best = max(
                pool,
                key=lambda c: (
                    int(c.difficulty not in seen_difficulties),
                    int(bool({str(Path(p).parent) for p in c.src_files} - seen_dirs)),
                    c.quality_score,
                    c.commit_ts,
                    -c.scan_order,
                ),
            )
            selected.append(best)
            used_shas.add(best.commit_sha)
            used_src_files.update(best.src_files)
            seen_difficulties.add(best.difficulty)
            seen_dirs.update(str(Path(p).parent) for p in best.src_files)
            picked_in_round = True
        if not picked_in_round:
            break

    # Pass 2: fill remaining unused candidates in quality_score / recency order.
    remaining = [c for c in candidates if c.commit_sha not in used_shas]
    remaining.sort(key=lambda c: (-c.quality_score, -c.commit_ts, c.scan_order))
    selected.extend(remaining)
    return selected


def _fill_tier_quota(
    tier_candidates: list[_CandidateRecord],
    quota: int,
    *,
    used_src_files: set[str],
    seen_dirs: set[str],
    verify_fn: Any = None,
) -> list[_CandidateRecord]:
    """Select up to `quota` candidates within a single tier preserving category & path diversity."""
    if quota <= 0 or not tier_candidates:
        return []
    bucket_order = ("bugfix", "feature", "refactor", "other")
    by_cat: dict[str, list[_CandidateRecord]] = {k: [] for k in bucket_order}
    for cand in tier_candidates:
        by_cat.get(cand.category, by_cat["other"]).append(cand)

    selected: list[_CandidateRecord] = []
    excluded_shas: set[str] = set()

    while len(selected) < quota:
        picked_in_round = False
        for cat in bucket_order:
            if len(selected) >= quota:
                break
            while len(selected) < quota:
                pool = [
                    c
                    for c in by_cat[cat]
                    if c.commit_sha not in excluded_shas
                    and set(c.src_files).isdisjoint(used_src_files)
                ]
                if not pool:
                    break
                best = max(
                    pool,
                    key=lambda c: (
                        int(bool({str(Path(p).parent) for p in c.src_files} - seen_dirs)),
                        c.quality_score,
                        c.commit_ts,
                        -c.scan_order,
                    ),
                )
                excluded_shas.add(best.commit_sha)
                if verify_fn is None or verify_fn(best):
                    selected.append(best)
                    used_src_files.update(best.src_files)
                    seen_dirs.update(str(Path(p).parent) for p in best.src_files)
                    picked_in_round = True
                    break
        if not picked_in_round:
            break

    if len(selected) < quota:
        remaining = [c for c in tier_candidates if c.commit_sha not in excluded_shas]
        remaining.sort(key=lambda c: (-c.quality_score, -c.commit_ts, c.scan_order))
        for cand in remaining:
            if len(selected) >= quota:
                break
            excluded_shas.add(cand.commit_sha)
            if verify_fn is None or verify_fn(cand):
                selected.append(cand)
                used_src_files.update(cand.src_files)
                seen_dirs.update(str(Path(p).parent) for p in cand.src_files)
    return selected


def _common_parent_dir(paths: list[str]) -> str:
    if not paths:
        return "."
    parts_list = [
        [] if Path(p).parent.as_posix() == "." else Path(p).parent.as_posix().split("/")
        for p in paths
    ]
    common: list[str] = []
    for segs in zip(*parts_list):
        if len(set(segs)) == 1:
            common.append(segs[0])
        else:
            break
    return "/".join(common) if common else "."


def _ancestor_dirs(start_dir: str) -> list[str]:
    if not start_dir or start_dir == ".":
        return ["."]
    parts = start_dir.split("/")
    dirs = ["/".join(parts[:i]) for i in range(len(parts), 0, -1)]
    dirs.append(".")
    return dirs


def _rel_to_pkg_root(path: str, pkg_root: str) -> str:
    if pkg_root == ".":
        return path
    prefix = pkg_root + "/"
    return path[len(prefix) :] if path.startswith(prefix) else path


def _infer_test_cmd(
    repo_path: Path,
    commit_sha: str,
    test_code_files: list[str],
    file_statuses: dict[str, str],
    git_env: dict[str, str],
) -> list[str] | None:
    """Infer a package-scoped verification test command from test files and repo manifests at commit_sha."""
    non_deleted = [p for p in test_code_files if file_statuses.get(p) != "D"]
    runnable = [p for p in non_deleted if Path(p).name.lower() != "conftest.py"]
    if not runnable:
        runnable = sorted({Path(p).parent.as_posix() for p in non_deleted})
    if not runnable:
        return None

    lang_sample = next((_language_for_path(p) for p in non_deleted if _language_for_path(p)), None)
    stack = "js_ts" if lang_sample in ("typescript", "javascript") else lang_sample

    if stack == "python":
        common_dir = _common_parent_dir(non_deleted)
        pkg_root = "."
        pyproject_txt: str | None = None
        pytest_ini_exists = False
        setup_cfg_txt: str | None = None
        for cand_dir in _ancestor_dirs(common_dir):
            pref = "" if cand_dir == "." else f"{cand_dir}/"
            pp = _git_show_file(repo_path, commit_sha, f"{pref}pyproject.toml", git_env)
            pi = _git_show_file(repo_path, commit_sha, f"{pref}pytest.ini", git_env)
            sc = _git_show_file(repo_path, commit_sha, f"{pref}setup.cfg", git_env)
            if pp is not None or pi is not None or sc is not None:
                pkg_root = cand_dir
                pyproject_txt = pp
                pytest_ini_exists = pi is not None
                setup_cfg_txt = sc
                break

        has_pytest_cfg = (
            pytest_ini_exists
            or (pyproject_txt is not None and "[tool.pytest" in pyproject_txt)
            or (
                setup_cfg_txt is not None
                and ("[tool:pytest]" in setup_cfg_txt or "[pytest]" in setup_cfg_txt)
            )
        )
        uses_unittest = False
        if not has_pytest_cfg:
            for tpath in runnable:
                tcontent = _git_show_file(repo_path, commit_sha, tpath, git_env)
                if tcontent is not None and _UNITTEST_IMPORT_RE.search(tcontent):
                    uses_unittest = True
                    break

        if has_pytest_cfg or not uses_unittest:
            cmd = ["pytest"]
            if pkg_root != "." and pyproject_txt is not None:
                cmd.extend(["-c", f"{pkg_root}/pyproject.toml", "-o", f"pythonpath={pkg_root}"])
            cmd.extend(["-q", *runnable])
            return cmd
        return ["python3", "-m", "unittest", "-v", *runnable]

    if stack == "js_ts":
        common_dir = _common_parent_dir(non_deleted)
        pkg_root = "."
        pkg_json_raw: str | None = None
        for cand_dir in _ancestor_dirs(common_dir):
            pref = "" if cand_dir == "." else f"{cand_dir}/"
            pj = _git_show_file(repo_path, commit_sha, f"{pref}package.json", git_env)
            if pj is not None:
                pkg_root = cand_dir
                pkg_json_raw = pj
                break

        runner: str | None = None
        if pkg_json_raw is not None:
            try:
                pkg_obj = json.loads(pkg_json_raw)
            except json.JSONDecodeError:
                pkg_obj = {}
            if isinstance(pkg_obj, dict):
                dev_deps = pkg_obj.get("devDependencies") or {}
                deps = pkg_obj.get("dependencies") or {}
                scripts = pkg_obj.get("scripts") or {}
                test_script = str(scripts.get("test", "")).lower() if isinstance(scripts, dict) else ""
                dep_names = set()
                if isinstance(dev_deps, dict):
                    dep_names.update(k.lower() for k in dev_deps)
                if isinstance(deps, dict):
                    dep_names.update(k.lower() for k in deps)
                if "vitest" in dep_names or "vitest" in test_script:
                    runner = "vitest"
                elif "jest" in dep_names or "jest" in test_script:
                    runner = "jest"

        rel_targets = [_rel_to_pkg_root(p, pkg_root) for p in runnable]
        if runner == "vitest":
            if pkg_root == ".":
                return ["npx", "vitest", "run", *rel_targets]
            return ["npm", "--prefix", pkg_root, "exec", "--", "vitest", "run", *rel_targets]
        if runner == "jest":
            if pkg_root == ".":
                return ["npx", "jest", *rel_targets]
            return ["npm", "--prefix", pkg_root, "exec", "--", "jest", *rel_targets]
        if pkg_root == ".":
            return ["npm", "test"]
        return ["npm", "--prefix", pkg_root, "test"]

    if stack == "go":
        pkgs = sorted(
            {
                "." if Path(p).parent.as_posix() == "." else f"./{Path(p).parent.as_posix()}"
                for p in runnable
            }
        )
        return ["go", "test", "-v", *pkgs]

    if stack == "rust":
        return ["cargo", "test"]

    return None


def _scan_existing_tasks(output_dir: Path) -> tuple[set[str], dict[str, list[Path]], int]:
    """Scan output_dir for existing mined SHAs, mined SHA dirs, and max TASK-NNN index."""
    existing_shas: set[str] = set()
    existing_sha_dirs: dict[str, list[Path]] = {}
    max_idx = 0
    if not output_dir.exists() or not output_dir.is_dir():
        return existing_shas, existing_sha_dirs, max_idx

    for entry in sorted(output_dir.iterdir()):
        if not entry.is_dir():
            continue
        m_num = _TASK_NUM_RE.match(entry.name)
        if m_num:
            max_idx = max(max_idx, int(m_num.group(1)))
        m_sha = _TASK_MINED_SHA_RE.match(entry.name)
        if m_sha:
            sha7 = m_sha.group(2)[:7].lower()
            existing_shas.add(sha7)
            existing_sha_dirs.setdefault(sha7, []).append(entry)
        meta_file = entry / "meta.json"
        if meta_file.is_file():
            try:
                raw = json.loads(meta_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                raw = None
            if isinstance(raw, dict):
                csha = raw.get("commit_sha")
                if isinstance(csha, str) and len(csha.strip()) >= 7:
                    existing_shas.add(csha.strip()[:7].lower())
    return existing_shas, existing_sha_dirs, max_idx


def _build_prompt_text(
    subject: str,
    stripped_body: str,
    src_files: list[str],
    prompt_hints: str,
    expected_interfaces: list[str] | list[tuple[str, str]],
    expected_cli_flags: list[str] | None = None,
) -> str:
    sections: list[str] = [f"# Task: {subject}"]
    if stripped_body:
        sections.append(f"## Problem Context\n{stripped_body}")

    if prompt_hints == "dir":
        scope_dirs = sorted(
            {
                "repository root" if str(Path(p).parent) == "." else f"{Path(p).parent.as_posix()}/"
                for p in src_files
            }
        )
        sections.append("## Affected Scope\n" + "\n".join(f"- `{d}`" for d in scope_dirs))
    elif prompt_hints == "files":
        sections.append("## Affected Modules\n" + "\n".join(f"- `{p}`" for p in sorted(src_files)))

    if expected_interfaces:
        rendered_ifaces: list[str] = []
        for entry in expected_interfaces:
            if isinstance(entry, tuple):
                sig, doc = entry
            else:
                sig, doc = entry, ""
            if doc:
                rendered_ifaces.append(f"- `{sig}`: {doc}")
            else:
                rendered_ifaces.append(f"- `{sig}`")
        iface_lines = "\n".join(rendered_ifaces)
        sections.append(
            "## Expected Interface\n"
            "Ensure compatibility with the following newly introduced public signatures:\n"
            f"{iface_lines}"
        )

    if expected_cli_flags:
        flag_lines = "\n".join(f"- `{flag}`" for flag in expected_cli_flags)
        sections.append(
            "## Expected CLI Flags\n"
            "Ensure compatibility with the following CLI flags referenced by tests:\n"
            f"{flag_lines}"
        )

    sections.append(
        "## Instructions\n"
        "Implement the requested change cleanly, keep edits minimal and focused on production code, "
        "and avoid modifying unrelated documentation, lockfiles, or dependency manifests."
    )
    return "\n\n".join(sections) + "\n"


def init_task_scaffold(tasks_dir: Path, task_id: str, base_commit: str = "HEAD") -> Path:
    """Scaffold a new benchmark task folder with prompt.md, base_commit.txt, and test_patch.diff."""
    task_path = tasks_dir / task_id
    task_path.mkdir(parents=True, exist_ok=True)
    (task_path / "base_commit.txt").write_text(f"{base_commit.strip()}\n", encoding="utf-8")
    (task_path / "prompt.md").write_text(
        f"# Task: {task_id}\n\n"
        "Describe the bug fix, feature, or multi-file refactoring requirement here.\n"
        "- Constraint: Maintain existing public APIs and verify all tests pass.\n",
        encoding="utf-8",
    )
    (task_path / "test_patch.diff").write_text("", encoding="utf-8")
    (task_path / "ground_truth.diff").write_text("", encoding="utf-8")
    return task_path


class TaskLoader:
    """Loads benchmark TaskSpec definitions from a directory."""

    @staticmethod
    def load_tasks(tasks_dir: Path) -> list[TaskSpec]:
        if not tasks_dir.exists():
            return []
        tasks: list[TaskSpec] = []
        for entry in sorted(tasks_dir.iterdir()):
            if not entry.is_dir():
                continue
            base_file = entry / "base_commit.txt"
            if not base_file.exists():
                base_file = entry / "base_sha.txt"
            prompt_file = entry / "prompt.md"
            if not prompt_file.exists():
                prompt_file = entry / "prompt.txt"
            if not base_file.exists() or not prompt_file.exists():
                continue

            test_patch = entry / "test_patch.diff"
            if not test_patch.exists():
                test_patch = entry / "eval_patch.diff"
            gt_patch = entry / "ground_truth.diff"
            test_cmd_file = entry / "test_cmd.txt"

            gt_lines = 0
            relevant_files: list[str] = []
            if gt_patch.exists():
                gt_text = gt_patch.read_text(encoding="utf-8")
                gt_lines = _count_diff_changed_lines(gt_text)
                relevant_files = _extract_files_from_diff(gt_text)

            per_task_cmd: list[str] | None = None
            if test_cmd_file.exists():
                raw_cmd = test_cmd_file.read_text(encoding="utf-8").strip()
                if raw_cmd:
                    per_task_cmd = shlex.split(raw_cmd)

            prompt_quality = "unknown"
            prompt_gaps: list[str] = []
            difficulty = "Medium"
            effort_score = 0
            recommended_timeout_seconds: int | None = None
            task_origin = "commit"
            parent_commit: str | None = None
            slicer_model: str | None = None
            meta_file = entry / "meta.json"
            if meta_file.is_file():
                try:
                    meta_obj = json.loads(meta_file.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                    meta_obj = None
                if isinstance(meta_obj, dict):
                    raw_quality = meta_obj.get("prompt_quality")
                    if raw_quality in ("ready", "needs_review"):
                        prompt_quality = str(raw_quality)
                    raw_gaps = meta_obj.get("prompt_gaps")
                    if isinstance(raw_gaps, list):
                        prompt_gaps = [str(item) for item in raw_gaps]
                    raw_diff = meta_obj.get("difficulty")
                    if raw_diff in DIFFICULTY_TIERS:
                        difficulty = str(raw_diff)
                    raw_effort = meta_obj.get("effort_score")
                    if _is_non_bool_int(raw_effort) and 0 <= raw_effort <= 100:
                        effort_score = raw_effort
                    raw_timeout = meta_obj.get("recommended_timeout_seconds")
                    if _is_non_bool_int(raw_timeout) and 1 <= raw_timeout <= 86400:
                        recommended_timeout_seconds = raw_timeout
                    raw_origin = meta_obj.get("task_origin")
                    if raw_origin in ("commit", "sliced_commit"):
                        task_origin = str(raw_origin)
                    raw_parent = meta_obj.get("parent_commit")
                    if isinstance(raw_parent, str) and raw_parent.strip():
                        parent_commit = raw_parent.strip()
                    raw_slicer_model = meta_obj.get("slicer_model")
                    if isinstance(raw_slicer_model, str) and raw_slicer_model.strip():
                        slicer_model = raw_slicer_model.strip()

            tasks.append(
                TaskSpec(
                    task_id=entry.name,
                    base_commit=base_file.read_text(encoding="utf-8").strip(),
                    prompt=prompt_file.read_text(encoding="utf-8").strip(),
                    test_patch_path=test_patch if test_patch.exists() else None,
                    ground_truth_patch_path=gt_patch if gt_patch.exists() else None,
                    relevant_files=relevant_files,
                    ground_truth_lines_changed=gt_lines,
                    test_cmd=per_task_cmd,
                    prompt_quality=prompt_quality,
                    prompt_gaps=prompt_gaps,
                    difficulty=difficulty,
                    effort_score=effort_score,
                    recommended_timeout_seconds=recommended_timeout_seconds,
                    task_origin=task_origin,
                    parent_commit=parent_commit,
                    slicer_model=slicer_model,
                )
            )
        return tasks


def _build_mined_meta(
    idx: int,
    task_id: str,
    subject: str,
    body_msg: str,
    src_files: list[str],
    test_files: list[str],
    *,
    difficulty: str = "Medium",
    effort_score: int = 0,
    effective_src_lines: int = 0,
    recommended_timeout_seconds: int = 600,
    category: str = "other",
    commit_sha: str = "",
    verified: bool = False,
    warnings: list[str] | None = None,
    prompt_quality: str = "ready",
    prompt_gaps: list[str] | None = None,
    prompt_source: str = "mined",
    prompt_synthesizer: str | None = None,
    task_origin: str = "commit",
    parent_commit: str | None = None,
    slicer_model: str | None = None,
) -> dict[str, Any]:
    title = " ".join(subject.split()) or task_id
    if len(title) > 120:
        title = title[:117] + "..."

    body_lines = body_msg.splitlines()
    start_idx = 0
    for i, raw_ln in enumerate(body_lines):
        if raw_ln.strip():
            if subject.strip() and raw_ln.strip() == subject.strip():
                start_idx = i + 1
            else:
                start_idx = i
            break

    para_lines: list[str] = []
    started = False
    for raw_ln in body_lines[start_idx:]:
        stripped = raw_ln.strip()
        if not stripped:
            if started:
                break
            continue
        started = True
        para_lines.append(stripped)
    summary = " ".join(" ".join(para_lines).split()) or title
    if len(summary) > 240:
        summary = summary[:237] + "..."

    criteria = (
        f"Pass tests in {', '.join(test_files[:3])}"
        f"{' (+more)' if len(test_files) > 3 else ''} (exit code 0, 0 regressions)."
    )
    files = ", ".join(src_files[:5]) + (" (+more)" if len(src_files) > 5 else "")
    return {
        "short_id": f"TASK-{idx:03d}",
        "title": title,
        "difficulty": difficulty,
        "effort_score": int(effort_score),
        "effective_src_lines": int(effective_src_lines),
        "recommended_timeout_seconds": int(recommended_timeout_seconds),
        "summary": summary,
        "criteria": criteria,
        "files": files,
        "category": category,
        "commit_sha": commit_sha,
        "verified": bool(verified),
        "warnings": list(warnings or []),
        "prompt_quality": prompt_quality,
        "prompt_gaps": list(prompt_gaps or []),
        "prompt_source": prompt_source,
        "prompt_synthesizer": prompt_synthesizer,
        "task_origin": task_origin,
        "parent_commit": parent_commit,
        "slicer_model": slicer_model,
    }


def _parse_raw_diff_entries(raw_out: str) -> tuple[bool, list[tuple[str, str]]]:
    """Parse `git diff --raw --no-renames` lines. Returns (has_submodule, [(status, path), ...])."""
    has_submodule = False
    entries: list[tuple[str, str]] = []
    for line in raw_out.splitlines():
        if not line.startswith(":"):
            continue
        meta_part, _, path_part = line.partition("\t")
        if not path_part:
            continue
        meta_tokens = meta_part[1:].split()
        if len(meta_tokens) < 5:
            continue
        old_mode, new_mode = meta_tokens[0], meta_tokens[1]
        status = meta_tokens[4][:1]
        if old_mode == "160000" or new_mode == "160000":
            has_submodule = True
        entries.append((status, path_part.strip()))
    return has_submodule, entries


class GitTaskMiner:
    """Scans a target Git repository's history for representative benchmark tasks."""

    def __init__(self, repo_path: Path) -> None:
        self.repo_path = repo_path.resolve()

    def _run_git(self, args: list[str], git_env: dict[str, str], check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-c", "core.quotepath=false", *args],
            cwd=self.repo_path,
            env=git_env,
            check=check,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    def _scan_commits(
        self,
        config: MineConfig,
        git_env: dict[str, str],
        *,
        merges_only: bool = False,
    ) -> list[tuple[str, str, int, str]]:
        cmd = ["log", "--format=%H|%P|%ct|%s", "-n", str(config.max_commits)]
        if merges_only:
            cmd.extend(["--first-parent", "--merges"])
        else:
            cmd.append("--no-merges")
        if config.since is not None:
            cmd.append(f"--since={config.since.strip()}")
        if config.until is not None:
            cmd.append(f"--until={config.until.strip()}")
        if config.rev_range is not None:
            cmd.append(config.rev_range.strip())
        cmd.append("--")

        proc = self._run_git(cmd, git_env, check=False)
        if proc.returncode != 0:
            raise ValueError(f"git log failed: {proc.stderr.strip() or proc.stdout.strip()}")
        rows: list[tuple[str, str, int, str]] = []
        for line in proc.stdout.splitlines():
            if not line.strip():
                continue
            parts = line.split("|", 3)
            if len(parts) < 4:
                continue
            commit_sha, parents_str, ts_str, subject = (
                parts[0].strip(),
                parts[1].strip(),
                parts[2].strip(),
                parts[3].strip(),
            )
            try:
                commit_ts = int(ts_str)
            except ValueError:
                commit_ts = 0
            rows.append((commit_sha, parents_str, commit_ts, subject))
        return rows

    def _evaluate_commit_static(
        self,
        commit_sha: str,
        parents_str: str,
        commit_ts: int,
        scan_order: int,
        subject: str,
        config: MineConfig,
        git_env: dict[str, str],
        existing_shas: set[str],
        rejection_counts: dict[str, int],
        sliceable_parents: list[_SliceableParent] | None = None,
    ) -> _CandidateRecord | None:
        # Gate 1: root_commit
        if not parents_str:
            rejection_counts["root_commit"] += 1
            return None
        parent_sha = parents_str.split()[0]

        # Gate 2: already_mined
        if not config.overwrite and commit_sha[:7].lower() in existing_shas:
            rejection_counts["already_mined"] += 1
            return None

        # Gate 3: noise_commit
        if not config.include_noise_commits and _NOISE_COMMIT_RE.match(subject):
            rejection_counts["noise_commit"] += 1
            return None

        # Gate 4: raw diff & submodule mode 160000 check
        raw_out = self._run_git(
            ["diff", "--raw", "--no-renames", parent_sha, commit_sha], git_env
        ).stdout
        has_submodule, raw_entries = _parse_raw_diff_entries(raw_out)
        if has_submodule:
            rejection_counts["binary_or_empty_diff"] += 1
            return None

        file_statuses: dict[str, str] = {}
        src_files: list[str] = []
        test_code_files: list[str] = []
        test_support_files: list[str] = []
        manifest_files: list[str] = []
        noise_file_count = 0

        for status, path in raw_entries:
            file_statuses[path] = status
            bucket = classify_changed_path(path)
            if bucket == "source_code":
                src_files.append(path)
            elif bucket == "test_code":
                test_code_files.append(path)
            elif bucket == "test_support":
                test_support_files.append(path)
            elif bucket == "manifest":
                manifest_files.append(path)
            else:
                noise_file_count += 1

        # Gate 5: manifest_change
        if manifest_files and not config.allow_manifest_changes:
            rejection_counts["manifest_change"] += 1
            return None

        # Gate 6: no_source_code
        if not src_files:
            rejection_counts["no_source_code"] += 1
            return None

        # Gate 7: no_test_code
        if not test_code_files:
            rejection_counts["no_test_code"] += 1
            return None

        # Gate 8: path_filter (include_paths, exclude_paths, languages)
        scoped_files = [*src_files, *test_code_files, *test_support_files]
        if config.include_paths and not all(
            any(_matches_repo_glob(p, pat) for pat in config.include_paths)
            for p in scoped_files
        ):
            rejection_counts["path_filter"] += 1
            return None
        if config.exclude_paths and any(
            any(_matches_repo_glob(p, pat) for pat in config.exclude_paths)
            for p in scoped_files
        ):
            rejection_counts["path_filter"] += 1
            return None
        if config.languages:
            allowed_langs = {lang.strip().lower() for lang in config.languages}
            if not all(_language_for_path(p) in allowed_langs for p in src_files):
                rejection_counts["path_filter"] += 1
                return None

        # Gate 9: mixed_stacks
        if not config.allow_mixed_stacks:
            stacks = {
                s
                for p in (*src_files, *test_code_files)
                if (s := _runtime_stack_for_path(p)) is not None
            }
            if len(stacks) > 1:
                rejection_counts["mixed_stacks"] += 1
                return None

        # Gate 10: extract diffs & reject binary/empty/mode-only
        src_diff = self._run_git(
            ["diff", "--no-renames", parent_sha, commit_sha, "--", *src_files], git_env
        ).stdout
        test_all_files = [*test_code_files, *test_support_files]
        test_diff = self._run_git(
            ["diff", "--no-renames", parent_sha, commit_sha, "--", *test_all_files], git_env
        ).stdout
        if test_support_files:
            test_code_diff = self._run_git(
                ["diff", "--no-renames", parent_sha, commit_sha, "--", *test_code_files], git_env
            ).stdout
        else:
            test_code_diff = test_diff

        if _has_binary_or_missing_hunks(src_diff) or _has_binary_or_missing_hunks(test_diff):
            rejection_counts["binary_or_empty_diff"] += 1
            return None

        src_lines = _count_diff_changed_lines(src_diff)
        if src_lines == 0:
            rejection_counts["binary_or_empty_diff"] += 1
            return None

        difficulty, effort_score, effective_src_lines, recommended_timeout = (
            _grade_difficulty_and_effort(src_lines, src_files, src_diff)
        )
        hunk_count = sum(1 for ln in src_diff.splitlines() if ln.startswith("@@ "))
        test_added_lines = _count_test_added_code_lines(test_code_diff)

        is_sliceable_parent = (
            sliceable_parents is not None
            and test_added_lines >= config.min_test_added_lines
            and 60 <= src_lines <= 1200
            and (
                src_lines > config.max_src_lines
                or effective_src_lines > config.max_src_lines
                or hunk_count >= 2
                or len(src_files) >= 2
            )
        )

        # Gate 11: size_bounds
        if (
            src_lines < config.min_src_lines
            or effective_src_lines > config.max_src_lines
            or len(src_files) > config.max_src_files
            or hunk_count > config.max_hunks
        ):
            if is_sliceable_parent and sliceable_parents is not None:
                p_cat = _classify_category(subject, "", src_files, file_statuses)
                p_score = 50 + (10 if p_cat != "other" else 0) + (5 if noise_file_count == 0 else 0)
                if test_added_lines >= 5 and _TEST_ASSERTION_RE.search(test_code_diff):
                    p_score += 10
                sliceable_parents.append(
                    _SliceableParent(
                        commit_sha=commit_sha,
                        commit_ts=commit_ts,
                        scan_order=scan_order,
                        quality_score=p_score,
                        test_code_files=tuple(test_code_files),
                        file_statuses=dict(file_statuses),
                    )
                )
            rejection_counts["size_bounds"] += 1
            return None

        # Gate 12: no_test_additions & max_test_added_lines
        if test_added_lines < config.min_test_added_lines:
            rejection_counts["no_test_additions"] += 1
            return None
        if test_added_lines > config.max_test_added_lines:
            rejection_counts["size_bounds"] += 1
            return None

        # Build prompt, extract interfaces, grade taxonomy & quality score
        raw_body = self._run_git(
            ["log", "-1", "--format=%b", commit_sha], git_env, check=False
        ).stdout
        stripped_body = _strip_verification_stat_lines(_strip_git_trailers(raw_body))
        prompt_source = "mined"
        if not stripped_body and len(parents_str.split()) == 1:
            harvested = _harvest_enclosing_merge_body(
                repo_path=self.repo_path,
                commit_sha=commit_sha,
                git_env=git_env,
                tip_ref=_derive_tip_ref(config.rev_range),
                commit_subject=subject,
            )
            if harvested:
                stripped_body = harvested
                prompt_source = "mined_with_merge_pr"
        warnings: list[str] = []
        if manifest_files:
            warnings.append("manifest_modified")
        if not stripped_body:
            warnings.append("sparse_commit_message")

        commit_text = f"{subject}\n{stripped_body}"
        expected_interfaces = _extract_expected_interfaces_with_docs(
            repo_path=self.repo_path,
            parent_sha=parent_sha,
            commit_sha=commit_sha,
            src_files=src_files,
            src_diff=src_diff,
            test_code_diff=test_code_diff,
            commit_text=commit_text,
            git_env=git_env,
        )
        if expected_interfaces:
            warnings.append("interface_inferred_from_diff")

        test_cli_flags = _extract_test_cli_flags(test_code_diff)
        missing_cli_flags = [f for f in test_cli_flags if not _cli_flag_mentioned(f, commit_text)]
        test_contract_literals = _extract_test_contract_literals(test_code_diff, src_diff)

        prompt_text = _build_prompt_text(
            subject=subject,
            stripped_body=stripped_body,
            src_files=src_files,
            prompt_hints=config.prompt_hints,
            expected_interfaces=expected_interfaces,
            expected_cli_flags=missing_cli_flags,
        )
        prompt_quality, prompt_gaps = _assess_prompt_readiness(
            prompt_text=prompt_text,
            warnings=warnings,
            test_cli_flags=test_cli_flags,
            test_contract_literals=test_contract_literals,
        )
        if config.require_ready and prompt_quality != "ready":
            rejection_counts["prompt_not_ready"] += 1
            return None

        category = _classify_category(subject, stripped_body, src_files, file_statuses)

        rec = _CandidateRecord(
            commit_sha=commit_sha,
            parent_sha=parent_sha,
            commit_ts=commit_ts,
            scan_order=scan_order,
            subject=subject,
            stripped_body=stripped_body,
            src_files=src_files,
            test_code_files=test_code_files,
            test_support_files=test_support_files,
            file_statuses=file_statuses,
            src_diff=src_diff,
            test_diff=test_diff,
            test_code_diff=test_code_diff,
            src_lines=src_lines,
            test_added_lines=test_added_lines,
            noise_file_count=noise_file_count,
            category=category,
            difficulty=difficulty,
            prompt_text=prompt_text,
            warnings=warnings,
            effort_score=effort_score,
            effective_src_lines=effective_src_lines,
            recommended_timeout_seconds=recommended_timeout,
            prompt_quality=prompt_quality,
            prompt_gaps=prompt_gaps,
            prompt_source=prompt_source,
        )
        rec.quality_score = _score_candidate(rec)
        if is_sliceable_parent and sliceable_parents is not None:
            sliceable_parents.append(
                _SliceableParent(
                    commit_sha=commit_sha,
                    commit_ts=commit_ts,
                    scan_order=scan_order,
                    quality_score=rec.quality_score,
                    test_code_files=tuple(test_code_files),
                    file_statuses=dict(file_statuses),
                )
            )
        return rec

    def _verify_candidate_in_worktree(
        self,
        rec: _CandidateRecord,
        config: MineConfig,
        git_env: dict[str, str],
        rejection_counts: dict[str, int],
    ) -> bool:
        cmd = (
            list(config.verify_cmd)
            if config.verify_cmd is not None
            else _infer_test_cmd(
                self.repo_path,
                rec.commit_sha,
                rec.test_code_files,
                rec.file_statuses,
                git_env,
            )
        )
        if cmd is None:
            rejection_counts["verify_no_test_cmd"] += 1
            return False

        with tempfile.TemporaryDirectory(prefix="swe_ai_bench_verify_") as tmp_patch_dir:
            patch_dir = Path(tmp_patch_dir)
            tmp_test_patch = patch_dir / "test_patch.diff"
            tmp_gt_patch = patch_dir / "ground_truth.diff"
            tmp_test_patch.write_text(rec.test_diff, encoding="utf-8")
            tmp_gt_patch.write_text(rec.src_diff, encoding="utf-8")

            with WorktreeSandbox(self.repo_path, rec.parent_sha) as sandbox:
                if not sandbox.apply_patch(tmp_test_patch):
                    rejection_counts["patch_check_failed"] += 1
                    return False
                rc_base, _out_base, timed_out_base = sandbox.run_command(
                    cmd, timeout_seconds=config.verify_timeout
                )
                if timed_out_base:
                    rejection_counts["verify_timeout"] += 1
                    return False
                if rc_base == 0:
                    rejection_counts["verify_base_passed"] += 1
                    return False

                if not sandbox.apply_patch(tmp_gt_patch):
                    rejection_counts["patch_check_failed"] += 1
                    return False
                rc_oracle, _out_oracle, timed_out_oracle = sandbox.run_command(
                    cmd, timeout_seconds=config.verify_timeout
                )
                if timed_out_oracle:
                    rejection_counts["verify_timeout"] += 1
                    return False
                if rc_oracle != 0:
                    rejection_counts["verify_oracle_failed"] += 1
                    return False

        rec.verified = True
        rec.test_cmd = list(cmd)
        return True

    def mine_tasks_with_summary(
        self,
        output_dir: Path,
        config: MineConfig | None = None,
    ) -> MiningSummary:
        cfg = config if config is not None else MineConfig()
        validate_mine_config(cfg, self.repo_path)
        git_env = _clean_git_env()

        existing_shas, existing_sha_dirs, max_existing_idx = _scan_existing_tasks(output_dir)
        rejection_counts: dict[str, int] = {k: 0 for k in REJECTION_REASON_KEYS}

        seen_scanned_shas: set[str] = set()
        accepted_shas: set[str] = set()
        seen_diff_fingerprints: set[str] = set()
        candidates: list[_CandidateRecord] = []
        sliceable_parents: list[_SliceableParent] = []
        scan_order = 0

        quotas = compute_difficulty_quotas(cfg.max_tasks, cfg.strategy, cfg.difficulty_mix)

        def _process_rows(rows: list[tuple[str, str, int, str]]) -> None:
            nonlocal scan_order
            for commit_sha, parents_str, commit_ts, subject in rows:
                if commit_sha in seen_scanned_shas:
                    continue
                seen_scanned_shas.add(commit_sha)
                parents = parents_str.split()
                if len(parents) > 1 and (
                    any(p in accepted_shas for p in parents[1:])
                    or (not cfg.overwrite and any(p[:7].lower() in existing_shas for p in parents[1:]))
                ):
                    scan_order += 1
                    continue
                rec = self._evaluate_commit_static(
                    commit_sha=commit_sha,
                    parents_str=parents_str,
                    commit_ts=commit_ts,
                    scan_order=scan_order,
                    subject=subject,
                    config=cfg,
                    git_env=git_env,
                    existing_shas=existing_shas,
                    rejection_counts=rejection_counts,
                    sliceable_parents=sliceable_parents,
                )
                scan_order += 1
                if rec is not None:
                    fp = hashlib.sha256(
                        f"{rec.src_diff}\x00{rec.test_diff}".encode("utf-8")
                    ).hexdigest()
                    if fp in seen_diff_fingerprints:
                        continue
                    seen_diff_fingerprints.add(fp)
                    accepted_shas.add(commit_sha)
                    candidates.append(rec)

        def _needs_auto_merge_fallback() -> bool:
            if len(candidates) < cfg.max_tasks:
                return True
            if quotas is None:
                return False
            tier_counts = {t: 0 for t in DIFFICULTY_TIERS}
            for cand in candidates:
                tier_counts[cand.difficulty] = tier_counts.get(cand.difficulty, 0) + 1
            return any(tier_counts[t] < quotas[t] for t in DIFFICULTY_TIERS)

        if cfg.history_mode == "merges":
            _process_rows(self._scan_commits(cfg, git_env, merges_only=True))
        elif cfg.history_mode == "commits":
            _process_rows(self._scan_commits(cfg, git_env, merges_only=False))
        else:
            _process_rows(self._scan_commits(cfg, git_env, merges_only=False))
            if _needs_auto_merge_fallback():
                _process_rows(self._scan_commits(cfg, git_env, merges_only=True))

        effective_verify = cfg.verify or (cfg.verify_cmd is not None)
        verify_fn = (
            (lambda c: self._verify_candidate_in_worktree(c, cfg, git_env, rejection_counts))
            if effective_verify
            else None
        )

        selected_records: list[_CandidateRecord] = []
        difficulty_shortfalls: dict[str, int] = {}
        sliced_task_count = 0
        slicer_warnings: list[str] = []

        if quotas is None:
            prioritized = _select_candidates(candidates, cfg.strategy)
            if verify_fn is not None:
                for rec in prioritized:
                    if len(selected_records) >= cfg.max_tasks:
                        break
                    if verify_fn(rec):
                        selected_records.append(rec)
            else:
                selected_records = prioritized[: cfg.max_tasks]
        else:
            by_tier: dict[str, list[_CandidateRecord]] = {t: [] for t in DIFFICULTY_TIERS}
            for cand in candidates:
                by_tier.get(cand.difficulty, by_tier["Medium"]).append(cand)
            used_src_files: set[str] = set()
            seen_dirs: set[str] = set()
            tier_counts_sel: dict[str, int] = {t: 0 for t in DIFFICULTY_TIERS}
            for tier in DIFFICULTY_TIERS:
                picked = _fill_tier_quota(
                    by_tier[tier],
                    quotas[tier],
                    used_src_files=used_src_files,
                    seen_dirs=seen_dirs,
                    verify_fn=verify_fn,
                )
                selected_records.extend(picked)
                tier_counts_sel[tier] = len(picked)

            remaining_shortfall = {
                t: quotas[t] - tier_counts_sel[t]
                for t in ("Easy", "Medium")
                if quotas[t] > tier_counts_sel[t]
            }
            if (
                remaining_shortfall
                and cfg.slice_on_shortfall
                and not cfg.dry_run
                and cfg.min_src_lines <= 120
                and sliceable_parents
            ):
                from swe_ai_bench.slicer import CommitSlicer, SliceConfig

                selected_shas = {r.commit_sha for r in selected_records}
                seen_parent_shas: set[str] = set()
                eligible_parents: list[_SliceableParent] = []
                for p in sorted(
                    sliceable_parents,
                    key=lambda item: (-item.quality_score, -item.commit_ts, item.scan_order),
                ):
                    if p.commit_sha in selected_shas or p.commit_sha in seen_parent_shas:
                        continue
                    seen_parent_shas.add(p.commit_sha)
                    eligible_parents.append(p)
                    if len(eligible_parents) >= cfg.slice_max_parents:
                        break

                if eligible_parents:
                    slicer = CommitSlicer(self.repo_path)
                    per_parent_k: dict[str, int] = {}
                    for parent in eligible_parents:
                        needed_tiers = tuple(
                            t for t in ("Easy", "Medium") if remaining_shortfall.get(t, 0) > 0
                        )
                        if not needed_tiers:
                            break
                        slice_cfg = SliceConfig(
                            tool=cfg.slice_tool,
                            model=cfg.slice_model,
                            command_template=cfg.slice_command_template,
                            timeout_seconds=cfg.slice_timeout_seconds,
                            max_attempts=cfg.slice_max_attempts,
                            max_slices_per_commit=min(5, sum(remaining_shortfall.values())),
                            target_difficulties=needed_tiers,
                            verify_cmd=cfg.verify_cmd,
                            verify_timeout=cfg.verify_timeout,
                            dry_run=False,
                            overwrite=cfg.overwrite,
                            min_src_lines=cfg.min_src_lines,
                            max_src_lines=120,
                            max_src_files=min(cfg.max_src_files, 4),
                            max_hunks=min(cfg.max_hunks, 14),
                            max_test_added_lines=cfg.max_test_added_lines,
                        )
                        try:
                            sl_summary = slicer.slice_commit(parent.commit_sha, None, slice_cfg)
                        except Exception as exc:
                            slicer_warnings.append(
                                f"Shortfall slicer skipped {parent.commit_sha[:7]}: {exc}"
                            )
                            continue
                        slicer_warnings.extend(sl_summary.warnings)
                        for sl in sl_summary.slices:
                            if remaining_shortfall.get(sl.difficulty, 0) <= 0:
                                continue
                            remaining_shortfall[sl.difficulty] -= 1
                            tier_counts_sel[sl.difficulty] += 1
                            sliced_task_count += 1
                            k_idx = per_parent_k.get(sl.parent_sha, 0) + 1
                            per_parent_k[sl.parent_sha] = k_idx
                            selected_records.append(
                                _CandidateRecord(
                                    commit_sha=sl.parent_sha,
                                    parent_sha=sl.parent_parent_sha,
                                    commit_ts=parent.commit_ts,
                                    scan_order=parent.scan_order,
                                    subject=sl.title,
                                    stripped_body="",
                                    src_files=list(sl.src_files),
                                    test_code_files=list(sl.test_code_files),
                                    test_support_files=[],
                                    file_statuses=dict(parent.file_statuses),
                                    src_diff=sl.src_diff,
                                    test_diff=sl.test_diff,
                                    test_code_diff=sl.test_diff,
                                    src_lines=sl.src_lines,
                                    test_added_lines=sl.test_added_lines,
                                    noise_file_count=0,
                                    category=sl.category,
                                    difficulty=sl.difficulty,
                                    prompt_text=sl.prompt_md,
                                    warnings=[],
                                    effort_score=sl.effort_score,
                                    effective_src_lines=sl.effective_src_lines,
                                    recommended_timeout_seconds=sl.recommended_timeout_seconds,
                                    verified=True,
                                    test_cmd=list(sl.test_cmd) if sl.test_cmd is not None else None,
                                    prompt_quality="ready",
                                    prompt_gaps=[],
                                    prompt_source="sliced",
                                    prompt_synthesizer=sl.slicer_model,
                                    task_origin="sliced_commit",
                                    parent_commit=sl.parent_sha,
                                    slicer_model=sl.slicer_model,
                                    slice_index=k_idx,
                                )
                            )

            for tier in DIFFICULTY_TIERS:
                deficit = quotas[tier] - tier_counts_sel[tier]
                if deficit > 0:
                    difficulty_shortfalls[tier] = deficit

        if not effective_verify and cfg.auto_test_cmd:
            for rec in selected_records:
                if rec.test_cmd is None:
                    rec.test_cmd = _infer_test_cmd(
                        self.repo_path,
                        rec.commit_sha,
                        rec.test_code_files,
                        rec.file_statuses,
                        git_env,
                    )

        start_idx = 1 if cfg.overwrite else (max_existing_idx + 1)
        if not cfg.dry_run:
            output_dir.mkdir(parents=True, exist_ok=True)
            if cfg.overwrite:
                for rec in selected_records:
                    sha7 = rec.commit_sha[:7].lower()
                    for old_dir in existing_sha_dirs.get(sha7, ()):
                        if old_dir.exists():
                            shutil.rmtree(old_dir)

        selected_tasks: list[TaskSpec] = []
        selected_summaries: list[MinedCandidateSummary] = []

        for offset, rec in enumerate(selected_records):
            idx = start_idx + offset
            task_id = (
                f"TASK-{idx:03d}-{rec.commit_sha[:7]}-s{rec.slice_index}"
                if rec.slice_index is not None
                else f"TASK-{idx:03d}-{rec.commit_sha[:7]}"
            )
            meta_payload = _build_mined_meta(
                idx=idx,
                task_id=task_id,
                subject=rec.subject,
                body_msg=rec.stripped_body,
                src_files=rec.src_files,
                test_files=rec.test_code_files,
                difficulty=rec.difficulty,
                effort_score=rec.effort_score,
                effective_src_lines=rec.effective_src_lines,
                recommended_timeout_seconds=rec.recommended_timeout_seconds,
                category=rec.category,
                commit_sha=rec.commit_sha,
                verified=rec.verified,
                warnings=rec.warnings,
                prompt_quality=rec.prompt_quality,
                prompt_gaps=rec.prompt_gaps,
                prompt_source=rec.prompt_source,
                prompt_synthesizer=rec.prompt_synthesizer,
                task_origin=rec.task_origin,
                parent_commit=rec.parent_commit,
                slicer_model=rec.slicer_model,
            )

            test_patch_path: Path | None = None
            gt_patch_path: Path | None = None
            if not cfg.dry_run:
                task_dir = output_dir / task_id
                task_dir.mkdir(parents=True, exist_ok=True)
                (task_dir / "base_commit.txt").write_text(f"{rec.parent_sha}\n", encoding="utf-8")
                (task_dir / "prompt.md").write_text(rec.prompt_text, encoding="utf-8")
                test_patch_path = task_dir / "test_patch.diff"
                gt_patch_path = task_dir / "ground_truth.diff"
                test_patch_path.write_text(rec.test_diff, encoding="utf-8")
                gt_patch_path.write_text(rec.src_diff, encoding="utf-8")
                (task_dir / "meta.json").write_text(
                    json.dumps(meta_payload, indent=2) + "\n", encoding="utf-8"
                )
                if rec.test_cmd is not None:
                    (task_dir / "test_cmd.txt").write_text(
                        shlex.join(rec.test_cmd) + "\n", encoding="utf-8"
                    )

            selected_tasks.append(
                TaskSpec(
                    task_id=task_id,
                    base_commit=rec.parent_sha,
                    prompt=rec.prompt_text.strip(),
                    test_patch_path=test_patch_path,
                    ground_truth_patch_path=gt_patch_path,
                    relevant_files=list(rec.src_files),
                    ground_truth_lines_changed=rec.src_lines,
                    test_cmd=list(rec.test_cmd) if rec.test_cmd is not None else None,
                    prompt_quality=rec.prompt_quality,
                    prompt_gaps=list(rec.prompt_gaps),
                    difficulty=rec.difficulty,
                    effort_score=rec.effort_score,
                    recommended_timeout_seconds=rec.recommended_timeout_seconds,
                    task_origin=rec.task_origin,
                    parent_commit=rec.parent_commit,
                    slicer_model=rec.slicer_model,
                )
            )
            selected_summaries.append(
                MinedCandidateSummary(
                    task_id=task_id,
                    commit_sha=rec.commit_sha,
                    category=rec.category,
                    difficulty=rec.difficulty,
                    src_files_count=len(rec.src_files),
                    src_lines=rec.src_lines,
                    test_added_lines=rec.test_added_lines,
                    verified=rec.verified,
                    warnings=tuple(rec.warnings),
                    meta=meta_payload,
                    prompt_quality=rec.prompt_quality,
                    prompt_gaps=tuple(rec.prompt_gaps),
                    effort_score=rec.effort_score,
                    effective_src_lines=rec.effective_src_lines,
                    recommended_timeout_seconds=rec.recommended_timeout_seconds,
                    task_origin=rec.task_origin,
                    parent_commit=rec.parent_commit,
                    slicer_model=rec.slicer_model,
                )
            )

        return MiningSummary(
            scanned_commits=len(seen_scanned_shas),
            candidates_passed_static=len(candidates),
            selected_tasks=selected_tasks,
            selected_summaries=selected_summaries,
            rejection_counts=rejection_counts,
            difficulty_quotas=quotas,
            difficulty_shortfalls=difficulty_shortfalls,
            sliced_task_count=sliced_task_count,
            slicer_warnings=slicer_warnings,
        )

    def mine_tasks(
        self,
        output_dir: Path,
        max_tasks: int = 10,
        *,
        config: MineConfig | None = None,
    ) -> list[TaskSpec]:
        cfg = config if config is not None else MineConfig(max_tasks=max_tasks)
        return self.mine_tasks_with_summary(output_dir=output_dir, config=cfg).selected_tasks
