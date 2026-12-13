"""Contamination-free isolated Git Snapshot Sandbox for Snapshot-Patch-Verify."""

from __future__ import annotations

from collections.abc import Collection
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

_GIT_ENV_STRIP_KEYS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)

_VENV_PTH_LOCK = threading.Lock()

RUN_TOKEN_ENV = "SWE_AI_BENCH_RUN_TOKEN"

SANDBOX_ISOLATION_MODES: tuple[str, ...] = ("hooks", "full", "none")

_HOOK_JSON_FILES: tuple[str, ...] = (
    "/".join((".agents", "hooks.json")),
    "/".join(("_agents", "hooks.json")),
    "/".join((".gemini", "hooks.json")),
)
_SETTINGS_HOOK_FILES: tuple[str, ...] = (
    "/".join((".claude", "settings.json")),
    "/".join((".claude", "settings.local.json")),
)
_FULL_ISOLATION_FILES: tuple[str, ...] = (
    "AGENTS.md",
    "CLAUDE.md",
    "".join(("GEMINI", ".md")),
    "DSH.md",
    "".join((".cursor", "rules")),
    "/".join((".github", "".join(("copilot", "-instructions.md")))),
)
_FULL_ISOLATION_DIRS: tuple[str, ...] = (
    ".agents",
    "_agents",
    ".claude",
    "/".join((".cursor", "rules")),
)
_AGY_ALLOWLISTED_AUTH_FILES: tuple[str, ...] = (
    "/".join((".gemini", "google_accounts.json")),
    "/".join((".gemini", "jetski-standalone-oauth-token")),
    "/".join((".gemini", "antigravity-unified-session")),
    "/".join((".gemini", "installation_id")),
    "/".join((".gemini", "antigravity-cli", "installation_id")),
    "/".join((".gemini", "antigravity-cli", "jetski_state.pbtxt")),
    "/".join((".gemini", "antigravity-cli", "settings.json")),
)


def _mkdir_0700(path_obj: Path) -> None:
    path_obj.mkdir(parents=True, exist_ok=True)
    os.chmod(path_obj, 0o700)


def _is_non_symlink_descendant_dir(root: Path, rel_parts: tuple[str, ...]) -> Path | None:
    if not os.path.lexists(root) or os.path.islink(root) or not root.is_dir():
        return None
    cur = root
    for part in rel_parts:
        cur = cur / part
        if os.path.islink(cur):
            return None
    if os.path.lexists(cur) and not os.path.islink(cur) and cur.is_dir():
        return cur
    return None


def _copy_allowlisted_regular_file(src_root: Path, rel_path: str, dst_root: Path) -> bool:
    """Copy a regular file from src_root/rel_path to dst_root/rel_path with 0o600 perms, rejecting symlinks."""
    if not rel_path or "\x00" in rel_path:
        return False
    rel_p = Path(rel_path)
    if rel_p.is_absolute() or ".." in rel_p.parts or not rel_p.parts:
        return False
    try:
        if not os.path.lexists(src_root) or os.path.islink(src_root) or not src_root.is_dir():
            return False
        cur_src = src_root
        for part in rel_p.parts[:-1]:
            cur_src = cur_src / part
            if not os.path.lexists(cur_src) or os.path.islink(cur_src) or not cur_src.is_dir():
                return False
        src_file = cur_src / rel_p.parts[-1]
        if not os.path.lexists(src_file) or os.path.islink(src_file):
            return False
        st = os.lstat(src_file)
        if not stat.S_ISREG(st.st_mode):
            return False

        cur_dst = dst_root
        for part in rel_p.parts[:-1]:
            cur_dst = cur_dst / part
            if os.path.islink(cur_dst):
                return False
            if not cur_dst.exists():
                cur_dst.mkdir(parents=True, exist_ok=True)
                os.chmod(cur_dst, 0o700)
            elif not cur_dst.is_dir():
                return False
        dst_file = cur_dst / rel_p.parts[-1]
        if os.path.islink(dst_file):
            return False
        dst_file.write_bytes(src_file.read_bytes())
        os.chmod(dst_file, 0o600)
        return True
    except OSError:
        return False


def _normalize_rel_control_path(raw: str) -> str:
    s = raw.replace("\\", "/").strip()
    while s.startswith("./"):
        s = s[2:]
    return s.strip("/")


def detect_active_user_hooks(home_dir: Path | None = None) -> list[str]:
    """Read-only check for active user-global agent hooks outside the target repository."""
    home = home_dir if home_dir is not None else Path.home()
    active: list[str] = []

    gemini_hooks = home / ".gemini" / "config" / "hooks.json"
    if gemini_hooks.is_file():
        try:
            data = json.loads(gemini_hooks.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(data, dict):
                for entry in data.values():
                    if not isinstance(entry, dict) or entry.get("enabled", True) is False:
                        continue
                    if any(
                        isinstance(entry.get(ev), list) and len(entry[ev]) > 0
                        for ev in ("PreToolUse", "PreInvocation", "Stop")
                    ):
                        active.append(str(gemini_hooks))
                        break
        except (OSError, json.JSONDecodeError):
            pass

    claude_settings = home / ".claude" / "settings.json"
    if claude_settings.is_file():
        try:
            data = json.loads(claude_settings.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(data, dict):
                hooks = data.get("hooks")
                if isinstance(hooks, dict) and any(bool(v) for v in hooks.values()):
                    active.append(str(claude_settings))
        except (OSError, json.JSONDecodeError):
            pass

    return sorted(set(active))


def sandbox_editable_paths(worktree_path: Path) -> list[str]:
    """Map parent-.venv editable install paths that live inside the parent repo onto this sandbox.

    The sandbox shares the parent `.venv` through a symlink, so editable `.pth` entries still point
    at the parent checkout (usually at a newer commit). Returning the sandbox equivalents lets callers
    prepend them to PYTHONPATH so sandbox code imports sandbox-local workspace packages.
    """
    wt_venv = worktree_path / ".venv"
    if not wt_venv.is_symlink():
        return []
    try:
        parent_venv = wt_venv.resolve()
    except OSError:
        return []
    parent_repo = parent_venv.parent
    mapped: list[str] = []
    seen: set[str] = set()
    for pth in sorted(parent_venv.glob("lib/python*/site-packages/*.pth")):
        try:
            lines = pth.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        for raw in lines:
            entry = raw.strip()
            if not entry or entry.startswith("import") or not os.path.isabs(entry):
                continue
            try:
                rel = Path(entry).resolve().relative_to(parent_repo)
            except (OSError, ValueError):
                continue
            if not rel.parts:
                continue
            candidate = worktree_path / rel
            cand_str = str(candidate)
            if candidate.is_dir() and cand_str not in seen:
                seen.add(cand_str)
                mapped.append(cand_str)
    return mapped


def _is_zombie(pid: int) -> bool:
    if sys.platform.startswith("linux"):
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="ignore")
            return stat.rsplit(")", 1)[-1].split()[0] == "Z"
        except (OSError, IndexError):
            return False
    try:
        out = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=5
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return False
    return out.startswith("Z")


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return not _is_zombie(pid)


def _path_inside(path_str: str, roots: tuple[str, ...]) -> bool:
    return any(path_str == root or path_str.startswith(root + os.sep) for root in roots)


def _discover_sandbox_pids(worktree_path: Path, run_token: str) -> set[int]:
    """PIDs whose cwd lies inside worktree_path or whose environment carries this sandbox's run token."""
    roots = tuple(sorted({str(worktree_path), str(worktree_path.resolve())}))
    needle = f"{RUN_TOKEN_ENV}={run_token}"
    found: set[int] = set()
    if sys.platform.startswith("linux") and Path("/proc").is_dir():
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            try:
                if _path_inside(os.readlink(entry / "cwd"), roots):
                    found.add(pid)
                    continue
            except OSError:
                pass
            try:
                if needle.encode("utf-8") in (entry / "environ").read_bytes().split(b"\x00"):
                    found.add(pid)
            except OSError:
                pass
        return found

    try:
        lsof_out = subprocess.run(
            ["lsof", "-n", "-P", "-w", "-d", "cwd", "-Fpn"],
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        lsof_out = ""
    cur_pid: int | None = None
    for line in lsof_out.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            cur_pid = int(line[1:])
        elif line.startswith("n") and cur_pid is not None and _path_inside(line[1:], roots):
            found.add(cur_pid)

    try:
        ps_out = subprocess.run(
            ["ps", "-E", "-ww", "-axo", "pid=,command="],
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        ps_out = ""
    for line in ps_out.splitlines():
        if needle not in line:
            continue
        head = line.strip().split(None, 1)
        if head and head[0].isdigit():
            found.add(int(head[0]))
    return found


def _signal_pid_or_group(pid: int, sig: int, own_pgid: int, matched: set[int]) -> None:
    """Signal the whole group only when its leader is itself a matched process; otherwise only the PID."""
    try:
        pgid = os.getpgid(pid)
    except (ProcessLookupError, PermissionError):
        return
    try:
        if pgid != own_pgid and pgid in matched:
            os.killpg(pgid, sig)
        else:
            os.kill(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def reap_sandbox_processes(worktree_path: Path, run_token: str) -> list[int]:
    """Terminate every process still running inside a sandbox (by cwd) or tagged with its run token."""
    if os.name != "posix" or not hasattr(os, "killpg"):
        return []
    own_pid = os.getpid()
    own_pgid = os.getpgrp()
    pids = sorted(p for p in _discover_sandbox_pids(worktree_path, run_token) if p != own_pid)
    matched = set(pids)
    live = [p for p in pids if _pid_alive(p)]
    for pid in live:
        _signal_pid_or_group(pid, signal.SIGTERM, own_pgid, matched)
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline and any(_pid_alive(p) for p in live):
        time.sleep(0.05)
    for pid in live:
        if _pid_alive(pid):
            _signal_pid_or_group(pid, signal.SIGKILL, own_pgid, matched)
    return pids


def _clean_git_env() -> dict[str, str]:
    """Return a copy of os.environ stripped of inherited Git hook repo-override vars."""
    env = os.environ.copy()
    for key in _GIT_ENV_STRIP_KEYS:
        env.pop(key, None)
    return env


def _terminate_process_group(proc: subprocess.Popen[str]) -> None:
    """Terminate a subprocess and its entire process group safely without signaling a reaped PID."""
    if proc.poll() is not None:
        return
    if os.name == "posix" and hasattr(os, "killpg"):
        try:
            pgid = os.getpgid(proc.pid)
        except ProcessLookupError:
            return
        try:
            os.killpg(pgid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
    else:
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass


_HARNESS_VERIFY_ENV_STRIP: tuple[str, ...] = (
    "CODEX_HOME",
    "CLAUDE_CONFIG_DIR",
    "ANTIGRAVITY_BRAIN_DIR",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_AUTH_TOKEN",
    "AGY_ADC_AUTH",
    "SWE_AI_BENCH_CREDENTIAL_MODE",
    "SWE_AI_BENCH_CREDENTIAL_HARNESS",
    "SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON",
)


def _build_worktree_pythonpath(worktree_path: Path, existing_pp: str = "") -> str:
    """Build PYTHONPATH prepending sandbox src/, worktree root, and mapped editable paths."""
    wt_paths: list[str] = []
    seen: set[str] = set()
    src_dir = worktree_path / "src"
    candidates: list[str] = []
    if src_dir.is_dir():
        candidates.append(str(src_dir))
    candidates.append(str(worktree_path))
    candidates.extend(sandbox_editable_paths(worktree_path))
    for path_str in candidates:
        if path_str and path_str not in seen:
            seen.add(path_str)
            wt_paths.append(path_str)
    clean_existing = existing_pp.strip()
    return os.pathsep.join(wt_paths + ([clean_existing] if clean_existing else []))


def run_command_in_worktree(
    worktree_path: Path,
    cmd: list[str],
    timeout_seconds: int = 300,
) -> tuple[int, str, bool]:
    """Run a verification command inside a sandbox with clean Git env, PYTHONPATH, .venv PATH, and PGID cleanup."""
    env = _clean_git_env()
    for harness_var in _HARNESS_VERIFY_ENV_STRIP:
        env.pop(harness_var, None)
    env["PYTHONPATH"] = _build_worktree_pythonpath(worktree_path, env.get("PYTHONPATH", ""))
    venv_dir = worktree_path / ".venv"
    venv_bin = venv_dir / "bin"
    if venv_bin.is_dir():
        env["VIRTUAL_ENV"] = str(venv_dir)
        existing_path = env.get("PATH", "")
        env["PATH"] = (
            f"{venv_bin}{os.pathsep}{existing_path}" if existing_path else str(venv_bin)
        )
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=worktree_path,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=(os.name == "posix"),
        )
    except Exception as exc:
        return 1, str(exc), False

    try:
        out, err = proc.communicate(timeout=timeout_seconds)
        rc = proc.returncode if proc.returncode is not None else 0
        return rc, f"{out}\n{err}", False
    except subprocess.TimeoutExpired:
        _terminate_process_group(proc)
        try:
            out, err = proc.communicate(timeout=2.0)
        except Exception:
            out, err = "", ""
        return 124, f"{out}\n{err}", True
    except Exception as exc:
        _terminate_process_group(proc)
        return 1, str(exc), False


def _unquote_diff_path(raw: str) -> str:
    val = raw.strip()
    if "\t" in val:
        val = val.split("\t", 1)[0].strip()
    if len(val) >= 2 and val.startswith('"') and val.endswith('"'):
        val = val[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return val


def _extract_patch_reset_targets(patch_text: str) -> list[str]:
    """Extract target file paths strictly from diff headers (between 'diff --git ' and '@@ ')."""
    targets: list[str] = []
    seen: set[str] = set()
    in_header = False
    for line in patch_text.splitlines():
        if line.startswith("diff --git "):
            in_header = True
            continue
        if line.startswith("@@ "):
            in_header = False
            continue
        if not in_header:
            continue
        if line.startswith("+++ "):
            raw_path = _unquote_diff_path(line[4:])
            if raw_path == "/dev/null":
                continue
            rel = raw_path[2:] if raw_path.startswith("b/") else raw_path
        elif line.startswith("--- "):
            raw_path = _unquote_diff_path(line[4:])
            if raw_path == "/dev/null":
                continue
            rel = raw_path[2:] if raw_path.startswith("a/") else raw_path
        else:
            continue
        if rel not in seen:
            seen.add(rel)
            targets.append(rel)
    return targets


def _resolve_safe_worktree_target(worktree_root: Path, rel_target: str) -> Path | None:
    """Validate that rel_target stays strictly within worktree_root without dereferencing final symlink."""
    if not rel_target or "\x00" in rel_target:
        return None
    rel_path = Path(rel_target)
    if rel_path.is_absolute() or ".." in rel_path.parts:
        return None
    try:
        root_resolved = worktree_root.resolve()
        un_deref = root_resolved / rel_path
        parent_resolved = un_deref.parent.resolve()
        parent_resolved.relative_to(root_resolved)
        resolved = un_deref.resolve()
        resolved.relative_to(root_resolved)
    except (OSError, ValueError):
        return None
    if resolved == root_resolved or un_deref == root_resolved:
        return None
    return un_deref


class IsolatedGlobalAgentEnv:
    """Ephemeral global CLI configuration sandbox isolating host skills, rules, hooks, and MCP servers."""

    def __init__(self, parent_dir: Path | None = None) -> None:
        self._parent_dir = parent_dir
        self._owns_parent: bool = parent_dir is None
        self._owned_parent: Path | None = None
        self._isolated_global_dir: Path | None = None
        self._isolated_home: Path | None = None
        self._isolated_brain_dir: Path | None = None
        self._isolated_codex_home: Path | None = None
        self._empty_mcp_config_path: Path | None = None
        self._isolated_keychains_link: Path | None = None

    @property
    def isolated_home(self) -> Path | None:
        """Ephemeral isolated HOME directory."""
        return self._isolated_home

    @property
    def isolated_brain_dir(self) -> Path | None:
        """Ephemeral isolated Antigravity brain directory."""
        return self._isolated_brain_dir

    @property
    def isolated_codex_home(self) -> Path | None:
        """Ephemeral isolated CODEX_HOME directory."""
        return self._isolated_codex_home

    @property
    def empty_mcp_config_path(self) -> Path | None:
        """Path to an empty MCP server config JSON."""
        return self._empty_mcp_config_path

    def __enter__(self) -> IsolatedGlobalAgentEnv:
        base_dir = self._parent_dir
        if base_dir is None:
            self._owned_parent = Path(tempfile.mkdtemp(prefix="swe_iso_global_"))
            os.chmod(self._owned_parent, 0o700)
            base_dir = self._owned_parent
        try:
            iso_root = base_dir / "isolated_global"
            _mkdir_0700(iso_root)

            iso_home = iso_root / "home"
            _mkdir_0700(iso_home)
            _mkdir_0700(iso_home / ".config")
            iso_gemini = iso_home / ".gemini"
            _mkdir_0700(iso_gemini)
            iso_agy_cli = iso_gemini / "antigravity-cli"
            _mkdir_0700(iso_agy_cli)
            iso_brain = iso_agy_cli / "brain"
            _mkdir_0700(iso_brain)

            iso_codex = iso_root / "codex_home"
            _mkdir_0700(iso_codex)

            empty_mcp = iso_root / "empty_mcp.json"
            empty_mcp.write_text('{"mcpServers":{}}\n', encoding="utf-8")
            os.chmod(empty_mcp, 0o600)

            real_home = Path.home()
            for rel in _AGY_ALLOWLISTED_AUTH_FILES:
                _copy_allowlisted_regular_file(real_home, rel, iso_home)

            if sys.platform == "darwin":
                real_keychains = _is_non_symlink_descendant_dir(real_home, ("Library", "Keychains"))
                if real_keychains is not None:
                    iso_lib = iso_home / "Library"
                    _mkdir_0700(iso_lib)
                    kc_link = iso_lib / "Keychains"
                    os.symlink(real_keychains, kc_link)
                    self._isolated_keychains_link = kc_link

            codex_env = os.environ.get("CODEX_HOME", "").strip()
            src_codex = Path(codex_env).expanduser() if codex_env else (real_home / ".codex")
            _copy_allowlisted_regular_file(src_codex, "auth.json", iso_codex)
            codex_cfg = iso_codex / "config.toml"
            codex_cfg.write_text("mcp_servers = {}\n", encoding="utf-8")
            os.chmod(codex_cfg, 0o600)

            self._isolated_global_dir = iso_root
            self._isolated_home = iso_home
            self._isolated_brain_dir = iso_brain
            self._isolated_codex_home = iso_codex
            self._empty_mcp_config_path = empty_mcp
            return self
        except Exception:
            self.__exit__(None, None, None)
            raise

    def build_env(self, base_env: dict[str, str] | None = None, *, tool: str = "") -> dict[str, str]:
        """Build tool-aware isolated environment variables preserving allowlisted auth and host toolchain caches."""
        env = dict(base_env or {})
        if self._isolated_home is None:
            return env
        tool_norm = tool.lower().strip()
        if tool_norm in ("antigravity", "agy"):
            env["HOME"] = str(self._isolated_home)
            env["XDG_CONFIG_HOME"] = str(self._isolated_home / ".config")
            if self._isolated_brain_dir is not None:
                env["ANTIGRAVITY_BRAIN_DIR"] = str(self._isolated_brain_dir)
            real_home = Path.home()
            go_cache_parts: tuple[str, ...] = (
                ("Library", "Caches", "go-build")
                if sys.platform == "darwin"
                else (".cache", "go-build")
            )
            toolchain_specs: tuple[tuple[str, tuple[str, ...]], ...] = (
                ("GOPATH", ("go",)),
                ("GOMODCACHE", ("go", "pkg", "mod")),
                ("GOCACHE", go_cache_parts),
                ("CARGO_HOME", (".cargo",)),
                ("RUSTUP_HOME", (".rustup",)),
            )
            for env_key, rel_parts in toolchain_specs:
                if env_key not in env and env_key not in os.environ:
                    candidate = _is_non_symlink_descendant_dir(real_home, rel_parts)
                    if candidate is not None:
                        env[env_key] = str(candidate)
        elif tool_norm in ("codex", "codex-cli"):
            if self._isolated_codex_home is not None:
                env["CODEX_HOME"] = str(self._isolated_codex_home)
        elif tool_norm in ("claude-code", "claude"):
            pass
        else:
            env["XDG_CONFIG_HOME"] = str(self._isolated_home / ".config")
            env["SWE_AI_BENCH_ISOLATED_HOME"] = str(self._isolated_home)
        return env

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if self._isolated_keychains_link is not None:
            self._isolated_keychains_link.unlink(missing_ok=True)
            self._isolated_keychains_link = None
        if self._owns_parent and self._owned_parent is not None:
            if self._owned_parent.exists():
                shutil.rmtree(self._owned_parent, ignore_errors=True)
            self._owned_parent = None
        elif self._isolated_global_dir is not None:
            if self._isolated_global_dir.exists():
                shutil.rmtree(self._isolated_global_dir, ignore_errors=True)
        self._isolated_global_dir = None
        self._isolated_home = None
        self._isolated_brain_dir = None
        self._isolated_codex_home = None
        self._empty_mcp_config_path = None


class WorktreeSandbox:
    """Context manager creating a contamination-free single-commit Git snapshot at base_commit."""

    RUN_TOKEN_ENV = RUN_TOKEN_ENV

    def __init__(
        self,
        repo_path: Path,
        base_commit: str,
        prefix: str = "swe_ai_bench_wt_",
        *,
        isolation: str = "none",
        exempt_paths: Collection[str] | None = None,
        isolate_global_config: bool = False,
    ) -> None:
        if isolation not in SANDBOX_ISOLATION_MODES:
            raise ValueError(
                f"Invalid sandbox isolation mode {isolation!r}; expected one of {SANDBOX_ISOLATION_MODES}."
            )
        self.repo_path = repo_path.resolve()
        self.base_commit = base_commit.strip()
        self.prefix = prefix
        self.isolation = isolation
        self.isolate_global_config = bool(isolate_global_config)
        self.exempt_paths: frozenset[str] = frozenset(
            norm for p in (exempt_paths or ()) if (norm := _normalize_rel_control_path(str(p)))
        )
        self._parent_tmp: Path | None = None
        self.worktree_path: Path = Path()
        self._snapshot_head_sha: str = ""
        self.last_patch_error: str = ""
        self.run_token: str = secrets.token_hex(8)
        self.isolated_paths: list[str] = []
        self._stashed_controls: dict[str, dict[str, Any]] = {}
        self._stash_counter: int = 0
        self._isolated_env: IsolatedGlobalAgentEnv | None = None

    @property
    def isolated_home(self) -> Path | None:
        """Ephemeral isolated HOME directory when isolate_global_config is enabled."""
        return self._isolated_env.isolated_home if self._isolated_env is not None else None

    @property
    def isolated_brain_dir(self) -> Path | None:
        """Ephemeral isolated Antigravity brain directory when isolate_global_config is enabled."""
        return self._isolated_env.isolated_brain_dir if self._isolated_env is not None else None

    @property
    def isolated_codex_home(self) -> Path | None:
        """Ephemeral isolated CODEX_HOME directory when isolate_global_config is enabled."""
        return self._isolated_env.isolated_codex_home if self._isolated_env is not None else None

    @property
    def empty_mcp_config_path(self) -> Path | None:
        """Path to an empty MCP server config JSON when isolate_global_config is enabled."""
        return self._isolated_env.empty_mcp_config_path if self._isolated_env is not None else None

    def _provision_isolated_global(self) -> None:
        if not self.isolate_global_config or self._parent_tmp is None:
            return
        iso_env = IsolatedGlobalAgentEnv(parent_dir=self._parent_tmp)
        iso_env.__enter__()
        self._isolated_env = iso_env

    def _backup_control_entry(self, rel_path: str, path_obj: Path) -> bool:
        """Back up a file or symlink outside worktree_path without dereferencing symlinks."""
        if rel_path in self._stashed_controls or self._parent_tmp is None:
            return rel_path in self._stashed_controls
        if os.path.islink(path_obj):
            self._stashed_controls[rel_path] = {
                "kind": "symlink",
                "target": os.readlink(path_obj),
            }
            return True
        if path_obj.is_file():
            stash_dir = self._parent_tmp / "stashed_controls"
            stash_dir.mkdir(parents=True, exist_ok=True)
            backup_file = stash_dir / f"ctrl_{self._stash_counter}"
            self._stash_counter += 1
            mode = path_obj.stat().st_mode
            backup_file.write_bytes(path_obj.read_bytes())
            self._stashed_controls[rel_path] = {
                "kind": "file",
                "backup": backup_file,
                "mode": mode,
            }
            return True
        return False

    def _resolve_unlinked_control_target(self, rel_path: str) -> Path | None:
        """Resolve rel_path inside worktree_path while rejecting any symlinked ancestor directory."""
        if not rel_path or not self.worktree_path.parts:
            return None
        rel_p = Path(rel_path)
        if rel_p.is_absolute() or ".." in rel_p.parts or not rel_p.parts:
            return None
        root_resolved = self.worktree_path.resolve()
        cur = root_resolved
        for part in rel_p.parts[:-1]:
            cur = cur / part
            if os.path.islink(cur):
                return None
            if cur.exists():
                if not cur.is_dir():
                    return None
                try:
                    cur.resolve().relative_to(root_resolved)
                except (OSError, ValueError):
                    return None
        return cur / rel_p.parts[-1]

    def _stash_and_remove_entry(self, rel_path: str) -> None:
        norm = _normalize_rel_control_path(rel_path)
        if not norm or norm in self.exempt_paths:
            return
        target = self._resolve_unlinked_control_target(norm)
        if target is None or not os.path.lexists(target):
            return
        if self._backup_control_entry(norm, target):
            target.unlink(missing_ok=True)
            if norm not in self.isolated_paths:
                self.isolated_paths.append(norm)

    def _stash_and_remove_dir_tree(self, rel_dir: str) -> None:
        norm_dir = _normalize_rel_control_path(rel_dir)
        if not norm_dir or norm_dir in self.exempt_paths:
            return
        root_dir = self._resolve_unlinked_control_target(norm_dir)
        if root_dir is None or not os.path.lexists(root_dir):
            return
        if os.path.islink(root_dir) or root_dir.is_file():
            self._stash_and_remove_entry(norm_dir)
            return

        def _walk_prune(cur_dir: Path, cur_rel: str) -> None:
            try:
                children = sorted(cur_dir.iterdir(), key=lambda p: p.name)
            except OSError:
                return
            for child in children:
                child_rel = f"{cur_rel}/{child.name}"
                if child_rel in self.exempt_paths:
                    continue
                if os.path.islink(child) or child.is_file():
                    self._stash_and_remove_entry(child_rel)
                elif child.is_dir():
                    _walk_prune(child, child_rel)
            try:
                if cur_dir.is_dir() and not os.path.islink(cur_dir) and not any(cur_dir.iterdir()):
                    cur_dir.rmdir()
            except OSError:
                pass

        _walk_prune(root_dir, norm_dir)

    def _apply_isolation(self) -> None:
        if self.isolation == "none":
            return
        if self.isolation == "hooks":
            for rel in _HOOK_JSON_FILES:
                self._stash_and_remove_entry(rel)
            for rel in _SETTINGS_HOOK_FILES:
                norm = _normalize_rel_control_path(rel)
                if not norm or norm in self.exempt_paths:
                    continue
                target = self._resolve_unlinked_control_target(norm)
                if target is None or not os.path.lexists(target):
                    continue
                if os.path.islink(target):
                    self._stash_and_remove_entry(norm)
                    continue
                if not target.is_file():
                    continue
                try:
                    raw_text = target.read_text(encoding="utf-8")
                    parsed = json.loads(raw_text)
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    self._stash_and_remove_entry(norm)
                    continue
                if not isinstance(parsed, dict):
                    self._stash_and_remove_entry(norm)
                    continue
                if "hooks" not in parsed:
                    continue
                if self._backup_control_entry(norm, target):
                    stripped = {k: v for k, v in parsed.items() if k != "hooks"}
                    if stripped:
                        target.write_text(json.dumps(stripped, indent=2) + "\n", encoding="utf-8")
                    else:
                        target.unlink(missing_ok=True)
                    if norm not in self.isolated_paths:
                        self.isolated_paths.append(norm)
        elif self.isolation == "full":
            for rel_dir in _FULL_ISOLATION_DIRS:
                self._stash_and_remove_dir_tree(rel_dir)
            for rel in (*_HOOK_JSON_FILES, *_SETTINGS_HOOK_FILES, *_FULL_ISOLATION_FILES):
                self._stash_and_remove_entry(rel)
        self.isolated_paths.sort()

    def restore_isolated_controls(self, skip_paths: Collection[str] | None = None) -> list[str]:
        """Restore stashed repo control files/symlinks before verification, skipping agent-edited paths."""
        if not self._stashed_controls or not self.worktree_path.parts:
            return []
        skip_set = {
            norm for p in (skip_paths or ()) if (norm := _normalize_rel_control_path(str(p)))
        }
        root_resolved = self.worktree_path.resolve()
        restored: list[str] = []
        for rel in sorted(self._stashed_controls.keys()):
            if rel in skip_set:
                continue
            rel_p = Path(rel)
            if rel_p.is_absolute() or ".." in rel_p.parts or not rel_p.parts:
                continue
            cur = root_resolved
            safe_parent = True
            for part in rel_p.parts[:-1]:
                cur = cur / part
                if os.path.islink(cur):
                    safe_parent = False
                    break
                if cur.exists():
                    if not cur.is_dir():
                        safe_parent = False
                        break
                else:
                    try:
                        cur.mkdir()
                    except OSError:
                        safe_parent = False
                        break
            if not safe_parent:
                continue
            try:
                cur.resolve().relative_to(root_resolved)
            except (OSError, ValueError):
                continue
            dest = cur / rel_p.parts[-1]
            meta = self._stashed_controls[rel]
            kind = meta.get("kind")
            if kind == "symlink":
                if os.path.lexists(dest):
                    if dest.is_dir() and not os.path.islink(dest):
                        shutil.rmtree(dest, ignore_errors=True)
                    else:
                        dest.unlink(missing_ok=True)
                os.symlink(str(meta["target"]), dest)
                restored.append(rel)
            elif kind == "file":
                backup: Path = meta["backup"]
                if backup.is_file():
                    if os.path.islink(dest):
                        dest.unlink(missing_ok=True)
                    elif dest.is_dir():
                        shutil.rmtree(dest, ignore_errors=True)
                    dest.write_bytes(backup.read_bytes())
                    try:
                        os.chmod(dest, stat.S_IMODE(int(meta["mode"])))
                    except OSError:
                        pass
                    restored.append(rel)
        self._stashed_controls.clear()
        return restored

    def agent_env(self, base_env: dict[str, str] | None = None, *, tool: str = "") -> dict[str, str]:
        """Extra env for the agent: run token, worktree PYTHONPATH, and optional global config isolation."""
        env = dict(base_env or {})
        env[RUN_TOKEN_ENV] = self.run_token
        existing_pp = env.get("PYTHONPATH", os.environ.get("PYTHONPATH", ""))
        env["PYTHONPATH"] = _build_worktree_pythonpath(self.worktree_path, existing_pp)
        if self.isolate_global_config and self._isolated_env is not None:
            env = self._isolated_env.build_env(env, tool=tool)
        return env

    def reap_processes(self) -> list[int]:
        """Kill processes left running inside this sandbox or tagged with its run token."""
        if self._parent_tmp is None or not self.worktree_path.parts:
            return []
        return reap_sandbox_processes(self.worktree_path, self.run_token)

    def _ensure_venv_symlink(self) -> None:
        for dep_dir in (".venv", "node_modules"):
            parent_dir = self.repo_path / dep_dir
            wt_dir = self.worktree_path / dep_dir
            if parent_dir.is_dir() and not wt_dir.exists() and not wt_dir.is_symlink():
                try:
                    wt_dir.symlink_to(parent_dir, target_is_directory=True)
                except OSError:
                    pass

    def _validate_base_commit(self) -> tuple[str, str]:
        ref = self.base_commit
        if (
            not ref
            or "\x00" in ref
            or any(ch.isspace() for ch in ref)
            or ref.startswith("-")
        ):
            raise ValueError(f"Invalid base_commit reference: {ref!r}")
        git_env = _clean_git_env()
        is_bare = (
            (self.repo_path / "HEAD").is_file()
            and (self.repo_path / "objects").is_dir()
            and not (self.repo_path / ".git").exists()
        )
        git_base = ["git", "--git-dir", str(self.repo_path)] if is_bare else ["git"]
        resolved_sha = subprocess.run(
            [*git_base, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"],
            cwd=self.repo_path,
            env=git_env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        resolved_git_dir = (
            str(self.repo_path)
            if is_bare
            else subprocess.run(
                ["git", "rev-parse", "--absolute-git-dir"],
                cwd=self.repo_path,
                env=git_env,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
        )
        return resolved_sha, resolved_git_dir

    def __enter__(self) -> WorktreeSandbox:
        resolved_sha, resolved_git_dir = self._validate_base_commit()
        self._parent_tmp = Path(tempfile.mkdtemp(prefix=self.prefix))
        root_name = f"swebench_{secrets.token_hex(4)}"
        while root_name == self.repo_path.name:
            root_name = f"swebench_{secrets.token_hex(4)}"
        self.worktree_path = self._parent_tmp / root_name
        try:
            self.worktree_path.mkdir(parents=True, exist_ok=True)
            tmp_index = self._parent_tmp / "export.index"
            export_env = _clean_git_env()
            export_env["GIT_DIR"] = resolved_git_dir
            export_env["GIT_WORK_TREE"] = str(self.worktree_path)
            export_env["GIT_INDEX_FILE"] = str(tmp_index)

            subprocess.run(
                ["git", "-c", "core.autocrlf=false", "read-tree", resolved_sha],
                cwd=self.worktree_path,
                env=export_env,
                check=True,
                capture_output=True,
                text=True,
            )
            subprocess.run(
                ["git", "-c", "core.autocrlf=false", "checkout-index", "-a", "-f"],
                cwd=self.worktree_path,
                env=export_env,
                check=True,
                capture_output=True,
                text=True,
            )
            tmp_index.unlink(missing_ok=True)
            self._apply_isolation()

            clean_env = _clean_git_env()
            subprocess.run(
                ["git", "init", "-b", "main"],
                cwd=self.worktree_path,
                env=clean_env,
                check=True,
                capture_output=True,
                text=True,
            )
            git_configs: list[tuple[str, str]] = [
                ("user.email", "benchmark@swe-ai-bench.local"),
                ("user.name", "SWE AI Bench"),
                ("commit.gpgsign", "false"),
                ("core.autocrlf", "false"),
            ]
            if self.isolation in ("hooks", "full"):
                git_configs.append(("core.hooksPath", "/dev/null"))
            for cfg_key, cfg_val in git_configs:
                subprocess.run(
                    ["git", "config", cfg_key, cfg_val],
                    cwd=self.worktree_path,
                    env=clean_env,
                    check=True,
                    capture_output=True,
                    text=True,
                )
            subprocess.run(
                ["git", "add", "-f", "-A"],
                cwd=self.worktree_path,
                env=clean_env,
                check=True,
                capture_output=True,
                text=True,
            )
            subprocess.run(
                [
                    "git",
                    "commit",
                    "--allow-empty",
                    "--no-verify",
                    "-m",
                    f"Base snapshot ({resolved_sha[:12]})",
                ],
                cwd=self.worktree_path,
                env=clean_env,
                check=True,
                capture_output=True,
                text=True,
            )
            self._snapshot_head_sha = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=self.worktree_path,
                env=clean_env,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            self._ensure_venv_symlink()
            self._provision_isolated_global()
            return self
        except Exception:
            if self._isolated_env is not None:
                self._isolated_env.__exit__(None, None, None)
                self._isolated_env = None
            if self._parent_tmp is not None and self._parent_tmp.exists():
                shutil.rmtree(self._parent_tmp, ignore_errors=True)
            raise

    def capture_diff_stats(self) -> dict[str, Any]:
        """Measure lines added, lines deleted, raw diff, and edited files BEFORE test patches are applied."""
        git_env = _clean_git_env()
        base_ref = self._snapshot_head_sha or "HEAD"
        unlinked_symlinks = False
        for dep_dir in (".venv", "node_modules"):
            wt_dep = self.worktree_path / dep_dir
            if wt_dep.is_symlink():
                wt_dep.unlink(missing_ok=True)
                unlinked_symlinks = True
        try:
            # Revert any incidental uv.lock sync mutations if uv.lock is tracked at base snapshot
            tracked_uv = subprocess.run(
                ["git", "cat-file", "-e", f"{base_ref}:uv.lock"],
                cwd=self.worktree_path,
                env=git_env,
                capture_output=True,
                text=True,
            )
            if tracked_uv.returncode == 0:
                subprocess.run(
                    ["git", "checkout", base_ref, "--", "uv.lock"],
                    cwd=self.worktree_path,
                    env=git_env,
                    capture_output=True,
                    text=True,
                )
            else:
                uv_lock_path = self.worktree_path / "uv.lock"
                if not uv_lock_path.is_symlink() and uv_lock_path.is_file():
                    uv_lock_path.unlink(missing_ok=True)
            # Stage untracked non-ignored files with intent-to-add so git diff counts new files created by agent
            subprocess.run(
                ["git", "add", "-N", "."],
                cwd=self.worktree_path,
                env=git_env,
                capture_output=True,
                text=True,
            )
            numstat = subprocess.run(
                ["git", "diff", "--numstat", base_ref],
                cwd=self.worktree_path,
                env=git_env,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            raw_diff = subprocess.run(
                ["git", "diff", base_ref],
                cwd=self.worktree_path,
                env=git_env,
                check=True,
                capture_output=True,
                text=True,
            ).stdout
        finally:
            if unlinked_symlinks:
                self._ensure_venv_symlink()

        lines_added = 0
        lines_deleted = 0
        edited_files: list[str] = []
        file_numstat: list[tuple[str, int, int]] = []

        for line in numstat.splitlines():
            parts = line.split("\t")
            if len(parts) >= 3:
                add_s, del_s, path_s = parts[0], parts[1], parts[2]
                if path_s.endswith("uv.lock"):
                    continue
                f_add = int(add_s) if add_s.isdigit() else 0
                f_del = int(del_s) if del_s.isdigit() else 0
                lines_added += f_add
                lines_deleted += f_del
                edited_files.append(path_s)
                file_numstat.append((path_s, f_add, f_del))

        return {
            "lines_added": lines_added,
            "lines_deleted": lines_deleted,
            "edited_files": edited_files,
            "file_numstat": file_numstat,
            "raw_diff": raw_diff,
        }

    def run_command(self, cmd: list[str], timeout_seconds: int = 300) -> tuple[int, str, bool]:
        """Execute a command inside this snapshot sandbox."""
        return run_command_in_worktree(self.worktree_path, cmd, timeout_seconds=timeout_seconds)

    def apply_patch(self, patch_path: Path | None) -> bool:
        """Apply a unified diff patch inside the sandbox after resetting touched targets to base snapshot."""
        self.last_patch_error = ""
        if patch_path is None or not patch_path.exists():
            return True
        patch_text = patch_path.read_text(encoding="utf-8")
        if not patch_text.strip():
            return True
        git_env = _clean_git_env()
        base_ref = self._snapshot_head_sha or "HEAD"
        targets = _extract_patch_reset_targets(patch_text)
        validated: list[tuple[str, Path]] = []
        for rel_target in targets:
            safe_path = _resolve_safe_worktree_target(self.worktree_path, rel_target)
            if safe_path is None:
                self.last_patch_error = f"Unsafe patch target outside sandbox: {rel_target!r}"
                return False
            validated.append((rel_target, safe_path))
        for rel_target, target_file in validated:
            chk = subprocess.run(
                ["git", "checkout", base_ref, "--", rel_target],
                cwd=self.worktree_path,
                env=git_env,
                capture_output=True,
                text=True,
            )
            if chk.returncode != 0 and (target_file.exists() or target_file.is_symlink()):
                target_file.unlink(missing_ok=True)
        res = subprocess.run(
            ["git", "apply", "--whitespace=nowarn", str(patch_path.resolve())],
            cwd=self.worktree_path,
            env=git_env,
            capture_output=True,
            text=True,
        )
        if res.returncode != 0:
            self.last_patch_error = (res.stderr or res.stdout or "git apply failed").strip()
            return False
        return True

    def _restore_parent_venv_editable_pths(self) -> None:
        parent_venv = self.repo_path / ".venv"
        if not parent_venv.exists() or self._parent_tmp is None:
            return
        wt_candidates = [str(self.worktree_path.resolve()), str(self.worktree_path)]
        repo_resolved = self.repo_path.resolve()
        with _VENV_PTH_LOCK:
            for pth in parent_venv.glob("lib/python*/site-packages/_editable_impl_*.pth"):
                try:
                    content = pth.read_text(encoding="utf-8").strip()
                    for wt_str in wt_candidates:
                        if wt_str in content:
                            rel_part = content.split(wt_str, 1)[1].lstrip("/")
                            target = repo_resolved / rel_part if rel_part else repo_resolved
                            pth.write_text(f"{target}\n", encoding="utf-8")
                            break
                except OSError:
                    pass

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.reap_processes()
        self._restore_parent_venv_editable_pths()
        if self._parent_tmp is not None:
            if self._isolated_env is not None:
                self._isolated_env.__exit__(exc_type, exc_val, exc_tb)
                self._isolated_env = None
            for dep_dir in (".venv", "node_modules"):
                wt_dep = self.worktree_path / dep_dir
                if wt_dep.is_symlink():
                    wt_dep.unlink(missing_ok=True)
            if self._parent_tmp.exists():
                shutil.rmtree(self._parent_tmp, ignore_errors=True)
