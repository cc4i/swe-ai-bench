# Lessons

Post-mortems and empirical measurements worth preserving across sessions.

Root agent directives (`AGENTS.md` plus the thin `CLAUDE.md` and `DSH.md` adapters) stay concise and navigable. Route knowledge to the container that fits its lifecycle:

| Knowledge Kind | Where It Belongs |
|---|---|
| Must always hold, mechanically decidable | Blocking `PreToolUse` hook (`.sdlc/scripts/agent_guard.py`) or CI gate |
| Recurring judgment or domain invariant | Skill under `.agents/skills/` paired with a regression test |
| Historical post-mortems, failure forensics, and measured timings | This file (`docs/references/lessons.md`) |

Order entries newest first. Add new post-mortems at the top with date, root cause, reproduction, and the permanent guard/test added.

---

## 2026-12-10: Live CLI Adapter, Brain Directory & Sandbox `.venv` Validation

**2026-12-10.** End-to-end Quickstart validation against an external polyglot repository surfaced 10 defects across `AntigravityAdapter` (`agy`) flags/slugs, brain discovery, `.venv` teardown timing, pricing aliases, and report timeout visibility that passed mocked unit tests.

- **Root cause:** (1) `AntigravityAdapter` omitted `--output-format json`, causing silent fallback to `250/80` heuristic tokens, while default brain discovery scanned only the IDE brain directory rather than both CLI and IDE brain directories; (2) `WorktreeSandbox.capture_diff_stats()` unlinked `<worktree>/.venv` permanently before `test_cmd` executed; (3) `DEFAULT_MATRIX` and `examples/matrix.example.json` used `claude-opus-5-5` (unrecognized by `agy`), while `MODEL_PRICING_PER_1M` lacked short `opus-5.5` slugs; (4) `_load_matrix_file()` silently fell back to `DEFAULT_MATRIX` when an explicit `--matrix` file was missing.
- **Why tests missed it:** Existing end-to-end tests used `CommandTemplateAdapter` with inline Python scripts echoing synthetic JSON rather than exercising real `agy` CLI flags, dual brain directories, target-repo `.venv` verification, or timed-out transcript recovery.
- **Permanent guard:** Regression tests in `tests/test_models_and_telemetry.py`, `tests/test_sandbox_and_miner.py`, and `tests/test_runner_and_report.py` lock `--output-format json`, dual-dir brain resolution with cross-tool isolation, `.venv` `try/finally` restoration and `PATH`/`VIRTUAL_ENV` propagation, fail-fast `--matrix` exit code `2`, 31-key pricing precedence, mined `meta.json` generation, and report timeout badges.

---

## Template Entry

**YYYY-MM-DD.** One-sentence summary of what failed and why it escaped earlier checks.

- **Root cause:** Concrete mechanism (library default, race condition, env mismatch).
- **Why tests missed it:** Explain the gap between test doubles and real behavior.
- **Permanent guard:** Link to the regression test, hook rule, or CI gate that prevents recurrence.
