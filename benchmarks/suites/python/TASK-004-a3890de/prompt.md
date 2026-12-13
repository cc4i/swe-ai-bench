# Strip Inherited `GIT_*` Hook Environment Variables in `WorktreeSandbox` and `GitTaskMiner`

## Problem Context

When `GitTaskMiner` or `WorktreeSandbox` runs inside a Git hook context (such as a pre-commit or pre-push hook) or any subprocess whose parent environment exports Git repository-override variables, child `git` processes inherit those variables from the parent environment. Because environment overrides such as `GIT_DIR` and `GIT_INDEX_FILE` take precedence over the subprocess working directory, Git commands meant for a target repository or an isolated temporary worktree are silently redirected to the enclosing repository's metadata and index.

This redirection breaks task mining and sandbox evaluation in multiple ways:

- `GitTaskMiner` inspects the wrong repository history or fails to extract commits and patches for the target repository.
- `WorktreeSandbox` fails to create or clean up detached worktrees, reports spurious file modifications from an unrelated index during diff inspection, or fails to apply task patches cleanly inside the worktree.

Both components need to isolate every child `git` invocation from inherited `GIT_*` environment variables while keeping the parent process environment intact.

## Requirements

1. **Sanitized Git environment helper**: Provide a helper function named `_clean_git_env` in `swe_ai_bench.sandbox` that builds and returns a fresh environment dictionary derived from the current process environment with all inherited variables beginning with the `GIT_` prefix removed.
2. **Non-mutating environment construction**: Creating the sanitized environment must leave the live process environment completely unchanged and preserve every non-Git environment variable (such as executable search paths, temporary directory locations, and locale settings).
3. **Isolated Git execution in `WorktreeSandbox`**: Every `git` subprocess launched by `WorktreeSandbox` across its full lifecycle—including worktree creation, checkout verification, tracked lockfile reset, diff and status calculation in `capture_diff_stats`, patch application in `apply_patch`, and worktree removal or pruning on exit—must execute with the sanitized environment from `_clean_git_env`.
4. **Isolated Git execution in `GitTaskMiner`**: Every `git` subprocess launched by `GitTaskMiner`—including commit log traversal, commit metadata inspection, file change discovery, and patch generation during `mine_tasks`—must execute with the sanitized environment from `_clean_git_env`.
5. **Minimal, focused scope**: Keep changes strictly confined to production modules under `src/swe_ai_bench/`, without modifying unrelated documentation, lockfiles, or dependency manifests.

## Public API & CLI Contracts

- **`swe_ai_bench.sandbox._clean_git_env`**:
  - Module-level callable exported from `swe_ai_bench.sandbox`.
  - Callable with zero required arguments.
  - Returns a new mapping of environment variable names to string values suitable for passing as the subprocess environment.
  - Excludes all environment variables whose names start with the `GIT_` prefix while retaining all other entries from the current process environment.
- **`swe_ai_bench.sandbox.WorktreeSandbox`**:
  - Preserves its existing constructor, context manager protocol, and public interface, including `worktree_path`, `capture_diff_stats`, and `apply_patch`.
  - Executes all internal `git` subprocesses using the sanitized environment so that entering the context manager creates an existing worktree directory at `worktree_path`, calling `capture_diff_stats` on an unmodified worktree reports an empty `edited_files` list, calling `apply_patch` on a valid patch file succeeds and returns `True`, and exiting the context manager removes the temporary worktree cleanly even when inherited `GIT_*` variables are set in the process environment.
- **`swe_ai_bench.miner.GitTaskMiner`**:
  - Preserves its existing constructor and `mine_tasks` interface and return types (objects exposing `base_commit` and `test_patch_path`).
  - Executes all internal `git` subprocesses using the sanitized environment so `mine_tasks` mines the specified target repository accurately regardless of inherited `GIT_*` variables in the process environment.
- **CLI contracts**: No new CLI flags, version strings, or user-facing output phrases are introduced; existing CLI commands invoking `GitTaskMiner` or `WorktreeSandbox` benefit automatically from the environment isolation.

## Edge Cases

- **Inherited repository and index overrides**: When `GIT_DIR` and `GIT_INDEX_FILE` are set in the process environment to point at an outer repository's metadata directory or index file, neither `GitTaskMiner` nor `WorktreeSandbox` may read from or write to that outer repository.
- **Additional `GIT_*` override variables**: Other Git hook and repository-scoping variables—such as `GIT_WORK_TREE`, common directory overrides, object directory pointers, alternate object directory lists, and prefix variables—must also be stripped by removing every variable starting with the `GIT_` prefix.
- **Parent environment preservation**: Calling `_clean_git_env`, mining tasks with `GitTaskMiner`, or entering and exiting `WorktreeSandbox` must not delete, overwrite, or mutate any key in the caller's live process environment.
- **Non-Git variable retention**: Essential runtime variables such as `PATH`, system library paths, temporary directory paths, and custom application variables must be preserved unchanged so `git` remains discoverable and executes reliably.
- **Clean parent environment**: When no `GIT_*` variables are present in the process environment, `_clean_git_env` returns a faithful copy of the current environment with no behavioral regression.
- **Cleanup during error paths**: If an exception occurs inside a `WorktreeSandbox` context block while inherited `GIT_*` variables are present, teardown must still run with the sanitized environment so worktree removal succeeds without corrupting an enclosing repository.

## Acceptance Criteria

- Importing `_clean_git_env` and `WorktreeSandbox` from `swe_ai_bench.sandbox` succeeds, and calling `_clean_git_env` with no arguments returns a new dictionary containing all non-Git entries from the current process environment and zero keys beginning with `GIT_`.
- Calling `_clean_git_env` does not modify the live process environment dictionary.
- With `GIT_DIR` and `GIT_INDEX_FILE` injected into the process environment, `GitTaskMiner.mine_tasks` against a target repository succeeds and produces the expected mined task entries with valid `base_commit` and `test_patch_path` values.
- Under the same polluted process environment, opening `WorktreeSandbox` at a mined task's `base_commit` creates an existing directory at `worktree_path`, reports an empty `edited_files` list from `capture_diff_stats` before any edits are made, applies the task's `test_patch_path` via `apply_patch` returning `True`, and cleans up the worktree cleanly upon context exit.
- All existing worktree sandboxing, tracked lockfile reset, and task mining behaviors continue to pass without regression when no `GIT_*` variables are set.

## Target Scope

- `src/swe_ai_bench/` (specifically the sandbox and task-mining modules responsible for `WorktreeSandbox`, `_clean_git_env`, and `GitTaskMiner`)
