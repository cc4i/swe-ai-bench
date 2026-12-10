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

    def apply_patch(self, patch_path: Path | None) -> bool:
        """Apply the ground-truth verification test patch inside the worktree."""
        if patch_path is None or not patch_path.exists():
            return True
        patch_text = patch_path.read_text(encoding="utf-8")
        if not patch_text.strip():
            return True
        git_env = _clean_git_env()
        # Reset any test files touched by patch_text so agent edits to test files never block ground-truth test_patch
        for line in patch_text.splitlines():
            if line.startswith("+++ b/"):
                rel_target = line[len("+++ b/") :].strip()
                target_file = self.worktree_path / rel_target
                chk = subprocess.run(
                    ["git", "checkout", "HEAD", "--", rel_target],
                    cwd=self.worktree_path,
                    env=git_env,
                    capture_output=True,
                    text=True,
                )
                if chk.returncode != 0 and target_file.exists():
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
