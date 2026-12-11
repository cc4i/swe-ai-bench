"""Task catalog loader, scaffolder, and representative Git commit history task miner."""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
import fnmatch
import hashlib
import json
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
from typing import Any

from swe_ai_bench.models import TaskSpec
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

_NON_PY_DECL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"^export\s+(?:default\s+)?(?:async\s+)?(?:function|class|interface|type|const)\s+(?P<name>[A-Za-z_]\w*)"
    ),
    re.compile(r"^func\s+(?:\([^)]+\)\s*)?(?P<name>[A-Z]\w*)"),
    re.compile(r"^pub(?:\([^)]+\))?\s+(?:async\s+)?(?:fn|struct|enum|trait)\s+(?P<name>[A-Za-z_]\w*)"),
    re.compile(
        r"^public\s+(?:static\s+)?(?:(?:final|abstract|readonly|sealed|synchronized|async)\s+)*"
        r"(?:(?:class|interface|enum|record)\s+(?P<type_name>[A-Za-z_]\w*)|"
        r"[\w<>\[\], ?]+\s+(?P<method_name>[A-Za-z_]\w*)\s*\()"
    ),
)

_IDENT_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*\b")

_TEST_ASSERTION_RE = re.compile(
    r"(?:\bdef\s+test_\w+|\bassert(?:Equal|NotEqual|True|False|Raises|In|NotIn|IsNone|IsNotNone)?\b|"
    r"\b(?:it|test|expect)\s*\(|\bfunc\s+Test\w+|#\[test\]|@Test\b)"
)

_UNITTEST_IMPORT_RE = re.compile(r"\b(?:import\s+unittest|from\s+unittest\b)")
_TASK_NUM_RE = re.compile(r"^TASK-(\d+)-")
_TASK_MINED_SHA_RE = re.compile(r"^TASK-(\d+)-([0-9a-fA-F]{7,40})$")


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
    min_src_lines: int = 1
    max_src_lines: int = 400
    max_src_files: int = 10
    min_test_added_lines: int = 1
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
    verified: bool = False
    test_cmd: list[str] | None = None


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

    if config.max_tasks < 1:
        raise ValueError("--max-tasks must be >= 1.")
    if config.max_commits < 1:
        raise ValueError("--max-commits must be >= 1.")
    if config.min_src_lines < 1:
        raise ValueError("--min-lines must be >= 1.")
    if config.max_src_lines < config.min_src_lines:
        raise ValueError("--max-lines must be >= --min-lines.")
    if config.max_src_files < 1:
        raise ValueError("--max-files must be >= 1.")
    if config.min_test_added_lines < 1:
        raise ValueError("--min-test-lines must be >= 1.")
    if config.verify_timeout < 1:
        raise ValueError("--verify-timeout must be >= 1.")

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


def _collect_py_public_symbols(source_text: str) -> tuple[dict[str, str], dict[tuple[str, str], str]]:
    """Return (top_level_sigs, class_method_sigs) for public Python AST definitions."""
    tree = ast.parse(source_text)
    top_level: dict[str, str] = {}
    class_methods: dict[tuple[str, str], str] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not node.name.startswith("_"):
                top_level[node.name] = _format_py_func_sig(node)
        elif isinstance(node, ast.ClassDef):
            if not node.name.startswith("_"):
                bases = ", ".join(ast.unparse(b) for b in node.bases)
                top_level[node.name] = f"class {node.name}({bases})" if bases else f"class {node.name}"
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and not item.name.startswith("_"):
                        class_methods[(node.name, item.name)] = (
                            f"class {node.name}: {_format_py_func_sig(item)}"
                        )
    return top_level, class_methods


def _has_binary_or_missing_hunks(diff_text: str) -> bool:
    """Return True if a unified diff has binary header markers or lacks any '@@ ' hunk header line."""
    has_hunk = False
    for line in diff_text.splitlines():
        if line.startswith(("Binary files ", "GIT binary patch")):
            return True
        if line.startswith("@@ "):
            has_hunk = True
    return not has_hunk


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
    test_added_lines = [
        ln[1:] for ln in test_code_diff.splitlines() if ln.startswith("+") and not ln.startswith("+++")
    ]
    test_idents = set(_IDENT_RE.findall("\n".join(test_added_lines)))
    if not test_idents:
        return []
    mentioned_idents = set(_IDENT_RE.findall(commit_text))

    sigs: list[str] = []
    seen_sigs: set[str] = set()

    def _add(sig: str) -> None:
        if sig and sig not in seen_sigs and len(sigs) < 15:
            seen_sigs.add(sig)
            sigs.append(sig)

    # 1. Python files via AST comparison
    for path in src_files:
        if _language_for_path(path) != "python":
            continue
        try:
            new_src = _git_show_file(repo_path, commit_sha, path, git_env)
            if new_src is None:
                continue
            old_src = _git_show_file(repo_path, parent_sha, path, git_env) or ""
            new_top, new_methods = _collect_py_public_symbols(new_src)
            old_top, old_methods = _collect_py_public_symbols(old_src) if old_src else ({}, {})
        except (subprocess.SubprocessError, SyntaxError, ValueError):
            continue
        for name, sig in new_top.items():
            if (
                name not in old_top
                and name in test_idents
                and not _py_signature_fully_mentioned(sig, name, mentioned_idents)
            ):
                _add(sig)
        for (cls_name, method_name), sig in new_methods.items():
            if (
                cls_name in old_top
                and (cls_name, method_name) not in old_methods
                and method_name in test_idents
                and not _py_signature_fully_mentioned(sig, method_name, mentioned_idents)
            ):
                _add(sig)

    # 2. Non-Python files via top-level declaration regex on added diff lines
    has_non_py = any(_language_for_path(p) not in (None, "python") for p in src_files)
    if has_non_py and len(sigs) < 15:
        cur_file: str | None = None
        in_header = False
        for line in src_diff.splitlines():
            if line.startswith("diff --git "):
                in_header = True
                cur_file = None
                continue
            if line.startswith("@@ "):
                in_header = False
                continue
            if in_header and line.startswith("+++ "):
                raw = _unquote_git_path(line[4:])
                if raw != "/dev/null":
                    cur_file = raw[2:] if raw.startswith("b/") else raw
                continue
            if in_header or not cur_file or _language_for_path(cur_file) in (None, "python"):
                continue
            if not (line.startswith("+") and not line.startswith("+++")):
                continue
            added = line[1:].strip()
            for pat in _NON_PY_DECL_PATTERNS:
                m = pat.match(added)
                if not m:
                    continue
                groups = m.groupdict()
                sym = groups.get("name") or groups.get("type_name") or groups.get("method_name")
                if sym and sym in test_idents and sym not in mentioned_idents:
                    _add(_truncate_signature_header(added))
                break

    return sigs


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


def _grade_difficulty(src_lines: int, src_files: list[str], src_diff: str) -> str:
    hunk_count = sum(1 for ln in src_diff.splitlines() if ln.startswith("@@ "))
    distinct_dirs = len({str(Path(p).parent) for p in src_files})
    n_files = len(src_files)
    if src_lines > 100 or n_files >= 4 or (n_files >= 3 and distinct_dirs >= 2):
        return "Hard"
    if src_lines <= 25 and n_files == 1 and hunk_count <= 2:
        return "Easy"
    return "Medium"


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
    expected_interfaces: list[str],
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
        iface_lines = "\n".join(f"- `{sig}`" for sig in expected_interfaces)
        sections.append(
            "## Expected Interface\n"
            "Ensure compatibility with the following newly introduced public signatures:\n"
            f"{iface_lines}"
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
    category: str = "other",
    commit_sha: str = "",
    verified: bool = False,
    warnings: list[str] | None = None,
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
        "summary": summary,
        "criteria": criteria,
        "files": files,
        "category": category,
        "commit_sha": commit_sha,
        "verified": bool(verified),
        "warnings": list(warnings or []),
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

        # Gate 11: size_bounds
        if (
            src_lines < config.min_src_lines
            or src_lines > config.max_src_lines
            or len(src_files) > config.max_src_files
        ):
            rejection_counts["size_bounds"] += 1
            return None

        # Gate 12: no_test_additions
        test_added_lines = _count_test_added_code_lines(test_code_diff)
        if test_added_lines < config.min_test_added_lines:
            rejection_counts["no_test_additions"] += 1
            return None

        # Build prompt, extract interfaces, grade taxonomy & quality score
        raw_body = self._run_git(
            ["log", "-1", "--format=%b", commit_sha], git_env, check=False
        ).stdout
        stripped_body = _strip_verification_stat_lines(_strip_git_trailers(raw_body))
        warnings: list[str] = []
        if manifest_files:
            warnings.append("manifest_modified")
        if not stripped_body:
            warnings.append("sparse_commit_message")

        expected_interfaces = _extract_expected_interfaces(
            repo_path=self.repo_path,
            parent_sha=parent_sha,
            commit_sha=commit_sha,
            src_files=src_files,
            src_diff=src_diff,
            test_code_diff=test_code_diff,
            commit_text=f"{subject}\n{stripped_body}",
            git_env=git_env,
        )
        if expected_interfaces:
            warnings.append("interface_inferred_from_diff")

        prompt_text = _build_prompt_text(
            subject=subject,
            stripped_body=stripped_body,
            src_files=src_files,
            prompt_hints=config.prompt_hints,
            expected_interfaces=expected_interfaces,
        )
        category = _classify_category(subject, stripped_body, src_files, file_statuses)
        difficulty = _grade_difficulty(src_lines, src_files, src_diff)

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
        )
        rec.quality_score = _score_candidate(rec)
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
        scan_order = 0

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

        if cfg.history_mode == "merges":
            _process_rows(self._scan_commits(cfg, git_env, merges_only=True))
        elif cfg.history_mode == "commits":
            _process_rows(self._scan_commits(cfg, git_env, merges_only=False))
        else:
            _process_rows(self._scan_commits(cfg, git_env, merges_only=False))
            if len(candidates) < cfg.max_tasks:
                _process_rows(self._scan_commits(cfg, git_env, merges_only=True))

        prioritized = _select_candidates(candidates, cfg.strategy)
        effective_verify = cfg.verify or (cfg.verify_cmd is not None)

        selected_records: list[_CandidateRecord] = []
        if effective_verify:
            for rec in prioritized:
                if len(selected_records) >= cfg.max_tasks:
                    break
                if self._verify_candidate_in_worktree(rec, cfg, git_env, rejection_counts):
                    selected_records.append(rec)
        else:
            selected_records = prioritized[: cfg.max_tasks]
            if cfg.auto_test_cmd:
                for rec in selected_records:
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
            task_id = f"TASK-{idx:03d}-{rec.commit_sha[:7]}"
            meta_payload = _build_mined_meta(
                idx=idx,
                task_id=task_id,
                subject=rec.subject,
                body_msg=rec.stripped_body,
                src_files=rec.src_files,
                test_files=rec.test_code_files,
                difficulty=rec.difficulty,
                category=rec.category,
                commit_sha=rec.commit_sha,
                verified=rec.verified,
                warnings=rec.warnings,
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
                )
            )

        return MiningSummary(
            scanned_commits=len(seen_scanned_shas),
            candidates_passed_static=len(candidates),
            selected_tasks=selected_tasks,
            selected_summaries=selected_summaries,
            rejection_counts=rejection_counts,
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
