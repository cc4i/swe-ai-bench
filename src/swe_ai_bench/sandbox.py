"""Ephemeral Git Worktree Sandbox for Snapshot-Patch-Verify isolation."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any

_GIT_ENV_STRIP_KEYS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)


def _clean_git_env() -> dict[str, str]:
    """Return a copy of os.environ stripped of inherited Git hook repo-override vars."""
    env = os.environ.copy()
    for key in _GIT_ENV_STRIP_KEYS:
        env.pop(key, None)
    return env


def run_command_in_worktree(
    worktree_path: Path,
    cmd: list[str],
    timeout_seconds: int = 300,
) -> tuple[int, str, bool]:
    """Run a verification command inside a worktree with clean Git env, PYTHONPATH, and .venv PATH."""
    env = _clean_git_env()
    wt_paths: list[str] = []
    src_dir = worktree_path / "src"
    if src_dir.is_dir():
        wt_paths.append(str(src_dir))
    wt_paths.append(str(worktree_path))
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = ":".join(wt_paths + ([existing_pp] if existing_pp else []))
    venv_dir = worktree_path / ".venv"
    venv_bin = venv_dir / "bin"
    if venv_bin.is_dir():
        env["VIRTUAL_ENV"] = str(venv_dir)
        existing_path = env.get("PATH", "")
        env["PATH"] = (
            f"{venv_bin}{os.pathsep}{existing_path}" if existing_path else str(venv_bin)
        )
    try:
        proc = subprocess.run(
            cmd,
            cwd=worktree_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
        return proc.returncode, f"{proc.stdout}\n{proc.stderr}", False
    except subprocess.TimeoutExpired as exc:
        out_part = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout.decode("utf-8", errors="ignore") if exc.stdout else "")
        err_part = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr.decode("utf-8", errors="ignore") if exc.stderr else "")
        return 124, f"{out_part}\n{err_part}", True
    except Exception as exc:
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


class WorktreeSandbox:
    """Context manager that spins up an isolated git worktree at base_commit and guarantees cleanup."""

    def __init__(self, repo_path: Path, base_commit: str, prefix: str = "swe_ai_bench_wt_") -> None:
        self.repo_path = repo_path.resolve()
        self.base_commit = base_commit.strip()
        self.prefix = prefix
        self._parent_tmp: Path | None = None
        self.worktree_path: Path = Path()

    def _ensure_venv_symlink(self) -> None:
        parent_venv = self.repo_path / ".venv"
        wt_venv = self.worktree_path / ".venv"
        if parent_venv.is_dir() and not wt_venv.exists() and not wt_venv.is_symlink():
            try:
                wt_venv.symlink_to(parent_venv, target_is_directory=True)
            except OSError:
                pass

    def __enter__(self) -> WorktreeSandbox:
        self._parent_tmp = Path(tempfile.mkdtemp(prefix=self.prefix))
        self.worktree_path = self._parent_tmp / "workspace"
        subprocess.run(
            [
                "git",
                "worktree",
                "add",
                "--detach",
                "--force",
                str(self.worktree_path),
                self.base_commit,
            ],
            cwd=self.repo_path,
            env=_clean_git_env(),
            check=True,
            capture_output=True,
            text=True,
        )
        self._ensure_venv_symlink()
        return self

    def capture_diff_stats(self) -> dict[str, Any]:
        """Measure lines added, lines deleted, raw diff, and edited files BEFORE test patches are applied."""
        git_env = _clean_git_env()
        wt_venv = self.worktree_path / ".venv"
        had_venv_symlink = wt_venv.is_symlink()
        if had_venv_symlink:
            wt_venv.unlink(missing_ok=True)
        try:
            # Revert any incidental uv.lock sync mutations if uv.lock is tracked at HEAD
            tracked_uv = subprocess.run(
                ["git", "ls-files", "--error-unmatch", "uv.lock"],
                cwd=self.worktree_path,
                env=git_env,
                capture_output=True,
                text=True,
            )
            if tracked_uv.returncode == 0:
                subprocess.run(
                    ["git", "checkout", "HEAD", "--", "uv.lock"],
                    cwd=self.worktree_path,
                    env=git_env,
                    capture_output=True,
                    text=True,
                )
            # Stage untracked non-ignored files with intent-to-add so git diff counts new files created by agent
            subprocess.run(
                ["git", "add", "-N", "."],
                cwd=self.worktree_path,
                env=git_env,
                capture_output=True,
                text=True,
            )
            numstat = subprocess.run(
                ["git", "diff", "--numstat"],
                cwd=self.worktree_path,
                env=git_env,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            raw_diff = subprocess.run(
                ["git", "diff"],
                cwd=self.worktree_path,
                env=git_env,
                check=True,
                capture_output=True,
                text=True,
            ).stdout
        finally:
            if had_venv_symlink:
                self._ensure_venv_symlink()

        lines_added = 0
        lines_deleted = 0
        edited_files: list[str] = []

        for line in numstat.splitlines():
            parts = line.split("\t")
            if len(parts) >= 3:
                add_s, del_s, path_s = parts[0], parts[1], parts[2]
                if path_s.endswith("uv.lock"):
                    continue
                if add_s.isdigit():
                    lines_added += int(add_s)
                if del_s.isdigit():
                    lines_deleted += int(del_s)
                edited_files.append(path_s)

        return {
            "lines_added": lines_added,
            "lines_deleted": lines_deleted,
            "edited_files": edited_files,
            "raw_diff": raw_diff,
        }

    def run_command(self, cmd: list[str], timeout_seconds: int = 300) -> tuple[int, str, bool]:
        """Execute a command inside this worktree sandbox."""
        return run_command_in_worktree(self.worktree_path, cmd, timeout_seconds=timeout_seconds)

    def apply_patch(self, patch_path: Path | None) -> bool:
        """Apply a unified diff patch inside the worktree after resetting touched targets safely."""
        if patch_path is None or not patch_path.exists():
            return True
        patch_text = patch_path.read_text(encoding="utf-8")
        if not patch_text.strip():
            return True
        git_env = _clean_git_env()
        targets = _extract_patch_reset_targets(patch_text)
        validated: list[tuple[str, Path]] = []
        for rel_target in targets:
            safe_path = _resolve_safe_worktree_target(self.worktree_path, rel_target)
            if safe_path is None:
                return False
            validated.append((rel_target, safe_path))
        for rel_target, target_file in validated:
            chk = subprocess.run(
                ["git", "checkout", "HEAD", "--", rel_target],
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
        return res.returncode == 0

    def _restore_parent_venv_editable_pths(self) -> None:
        parent_venv = self.repo_path / ".venv"
        if not parent_venv.exists() or self._parent_tmp is None:
            return
        for pth in parent_venv.glob("lib/python*/site-packages/_editable_impl_*.pth"):
            try:
                content = pth.read_text(encoding="utf-8").strip()
                if str(self.worktree_path) in content:
                    rel_part = content.split(str(self.worktree_path), 1)[1].lstrip("/")
                    pth.write_text(f"{self.repo_path / rel_part}\n", encoding="utf-8")
            except OSError:
                pass

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self._restore_parent_venv_editable_pths()
        if self._parent_tmp is not None:
            git_env = _clean_git_env()
            wt_venv = self.worktree_path / ".venv"
            if wt_venv.is_symlink():
                wt_venv.unlink(missing_ok=True)
            if self.worktree_path and self.worktree_path.exists():
                subprocess.run(
                    ["git", "worktree", "remove", "--force", str(self.worktree_path)],
                    cwd=self.repo_path,
                    env=git_env,
                    capture_output=True,
                    text=True,
                )
            if self._parent_tmp.exists():
                shutil.rmtree(self._parent_tmp, ignore_errors=True)
            subprocess.run(
                ["git", "worktree", "prune"],
                cwd=self.repo_path,
                env=git_env,
                capture_output=True,
                text=True,
            )
