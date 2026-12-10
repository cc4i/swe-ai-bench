"""Task catalog loader, scaffolder, and automated Git commit history task miner."""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess

from swe_ai_bench.models import TaskSpec
from swe_ai_bench.sandbox import _clean_git_env


def _is_test_path(file_path: str) -> bool:
    norm = file_path.lower()
    parts = norm.split("/")
    filename = parts[-1]
    return (
        "test" in parts
        or "tests" in parts
        or "__tests__" in parts
        or filename.startswith("test_")
        or filename.endswith("_test.py")
        or filename.endswith(".test.ts")
        or filename.endswith(".spec.ts")
        or filename.endswith(".test.js")
        or filename.endswith("_test.go")
    )


def _count_diff_changed_lines(diff_text: str) -> int:
    count = 0
    for line in diff_text.splitlines():
        if (line.startswith("+") and not line.startswith("+++")) or (
            line.startswith("-") and not line.startswith("---")
        ):
            count += 1
    return count


def _extract_files_from_diff(diff_text: str) -> list[str]:
    files: list[str] = []
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            match = re.search(r"b/(.+)$", line)
            if match:
                files.append(match.group(1).strip())
    return files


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
                    import shlex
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
) -> dict[str, str]:
    title = " ".join(subject.split()) or task_id
    if len(title) > 120:
        title = title[:117] + "..."

    para_lines: list[str] = []
    started = False
    for raw_ln in body_msg.splitlines()[1:]:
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
        "difficulty": "Standard",
        "summary": summary,
        "criteria": criteria,
        "files": files,
    }


class GitTaskMiner:
    """Scans a target Git repository's history for commits that modify both source code and tests."""

    def __init__(self, repo_path: Path) -> None:
        self.repo_path = repo_path.resolve()

    def mine_tasks(self, output_dir: Path, max_tasks: int = 10) -> list[TaskSpec]:
        output_dir.mkdir(parents=True, exist_ok=True)
        git_env = _clean_git_env()
        log_out = subprocess.run(
            ["git", "log", "--no-merges", "--format=%H|%P|%s", "-n", "100"],
            cwd=self.repo_path,
            env=git_env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

        mined_specs: list[TaskSpec] = []
        idx = 1

        for line in log_out.splitlines():
            if len(mined_specs) >= max_tasks:
                break
            parts = line.split("|", 2)
            if len(parts) < 3:
                continue
            commit_sha, parent_sha, subject = parts[0].strip(), parts[1].strip(), parts[2].strip()
            if not parent_sha:
                continue
            parent_sha = parent_sha.split()[0]

            changed_out = subprocess.run(
                ["git", "diff", "--name-only", parent_sha, commit_sha],
                cwd=self.repo_path,
                env=git_env,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            changed_files = [f.strip() for f in changed_out.splitlines() if f.strip()]
            test_files = [f for f in changed_files if _is_test_path(f)]
            src_files = [f for f in changed_files if not _is_test_path(f)]

            if not test_files or not src_files:
                continue

            test_diff = subprocess.run(
                ["git", "diff", parent_sha, commit_sha, "--", *test_files],
                cwd=self.repo_path,
                env=git_env,
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            src_diff = subprocess.run(
                ["git", "diff", parent_sha, commit_sha, "--", *src_files],
                cwd=self.repo_path,
                env=git_env,
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            body_msg = subprocess.run(
                ["git", "log", "-1", "--format=%B", commit_sha],
                cwd=self.repo_path,
                env=git_env,
                capture_output=True,
                text=True,
            ).stdout.strip() or subject

            task_id = f"TASK-{idx:03d}-{commit_sha[:7]}"
            task_dir = output_dir / task_id
            task_dir.mkdir(parents=True, exist_ok=True)

            prompt_text = (
                f"# Task: {subject}\n\n"
                f"## Problem Context\n{body_msg}\n\n"
                f"## Affected Modules\n"
                + "\n".join(f"- `{p}`" for p in src_files)
                + "\n\n## Instructions\n"
                "Implement the fix or feature described above in the repository and ensure all tests pass.\n"
            )

            (task_dir / "base_commit.txt").write_text(f"{parent_sha}\n", encoding="utf-8")
            (task_dir / "prompt.md").write_text(prompt_text, encoding="utf-8")
            test_patch_path = task_dir / "test_patch.diff"
            gt_patch_path = task_dir / "ground_truth.diff"
            test_patch_path.write_text(test_diff, encoding="utf-8")
            gt_patch_path.write_text(src_diff, encoding="utf-8")
            meta_payload = _build_mined_meta(
                idx=idx,
                task_id=task_id,
                subject=subject,
                body_msg=body_msg,
                src_files=src_files,
                test_files=test_files,
            )
            (task_dir / "meta.json").write_text(
                json.dumps(meta_payload, indent=2) + "\n", encoding="utf-8"
            )

            gt_lines = _count_diff_changed_lines(src_diff)
            mined_specs.append(
                TaskSpec(
                    task_id=task_id,
                    base_commit=parent_sha,
                    prompt=prompt_text.strip(),
                    test_patch_path=test_patch_path,
                    ground_truth_patch_path=gt_patch_path,
                    relevant_files=src_files,
                    ground_truth_lines_changed=gt_lines,
                )
            )
            idx += 1

        return mined_specs
