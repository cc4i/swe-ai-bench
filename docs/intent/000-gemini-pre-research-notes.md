# Retrieved Pre-Research Transcript ([redacted private share link])

**Short Link**: [redacted private share link]  
**Resolved Share URL**: [redacted private share link]  
**Title**: *Benchmarking Coding Agent Tools And Models*

---

## Turn 1: Isolating the Matrix (Model-vs-Model vs. Tool-vs-Tool)

> **User Prompt 1**:  
> *"I use same tool - antigravity with different mode for my coding tasks, how to build a benchmarks it would be able to benchmark behavior & performances against different models in same tool (Opus 5.5 vs Gemini 4 Neon in Antigravity) or same model in different tool (Claude code vs antigravity)"*

### Key Takeaways Extracted:
1. **Two-Axis Variable Isolation**:
   - **Model vs. Model (e.g., Opus 5.5 vs. Gemini 4 Neon in Antigravity)**: Fixed tool scaffolding, MCP servers, system prompt, workspace indexing; independent variable is the underlying LLM.
   - **Tool vs. Tool (e.g., Claude Code CLI vs. Antigravity)**: Fixed base LLM and codebase state; independent variable is the agent harness & interface.
2. **Task Archetypes**:
   - Bug Fixing (regression-based), Multi-File Refactoring, Greenfield Feature Implementation, and Environment & Tool Calling.

---

## Turn 2: The 4 Telemetry & Scoring Layers

> **Follow-up / Deep-Dive**: Statistical & Telemetry Breakdown (`BenchmarkRunRecord` JSON Schema)

### Key Takeaways Extracted:
1. **Layer 1: Functional Correctness**:
   - `Pass@1` (Zero-shot verification)
   - **Regression Delta**: $\Delta_{\text{reg}} = \text{Tests}_{\text{broken}} - \text{Tests}_{\text{fixed}}$
   - Verification Loop Convergence
2. **Layer 2: Trajectory & Navigation Efficiency**:
   - **Turns-to-Resolution (TTR)**: `total_turns`
   - **File Search Efficiency (Precision)**: $\frac{\text{Relevant Files Edited or Inspected}}{\text{Total Files Opened/Read}}$ (`file_relevance_precision`)
   - **Patch Error Rate**: `patch_application_failures`
   - **Error Self-Correction Ratio**: $\frac{\text{Terminal/Linter Errors Resolved}}{\text{Total Errors Triggered}}$
3. **Layer 3: Context Dynamics & Econometric Cost**:
   - Input / Output Token Ratio ($T_{\text{in}} : T_{\text{out}}$)
   - **Cost-Per-Resolved-Task (CPRT)**: USD ($) per green test (`cprt_usd`)
   - Wall-Clock Latency (`wall_clock_seconds`)
4. **Layer 4: Code Quality & Surgical Hygiene**:
   - **Diff Churn Ratio**: $\text{Churn} = \frac{\text{Lines Added} + \text{Lines Deleted}}{\text{Ground Truth Lines Changed}}$ (`diff_churn_score`)
   - Dependency Hallucination Rate (`dependency_hallucination_count`)
   - Linter / Type-Check Delta (`new_linter_warnings`)

---

## Turn 3: Hooking into a Real Project (`Snapshot-Patch-Verify`)

> **User Prompt 2**:  
> *"How to hook this process into a real project?"*

### Key Takeaways Extracted:
1. **Snapshot-Patch-Verify Pattern**:
   - Never run `git clean -fdx` or mutate the active working branch.
   - Use **ephemeral `git worktree` sandboxes** (`git worktree add <path> <BASE_COMMIT_SHA>` and `git worktree remove --force <path>`).
2. **Task Structure (`.evals/tasks/TASK-001/`)**:
   - `prompt.md` (what the agent sees)
   - `base_commit.txt` / `base_sha.txt` (SHA before the bug was fixed)
   - `test_patch.diff` / `eval_patch.diff` (hidden `FAIL_TO_PASS` tests applied *only after* the agent finishes and *after* git diff churn is measured).

---

## Turn 4: 100% Automated Headless Execution (`claude` & `agy`)

> **User Prompt 3**:  
> *"It’s must be automated process rather than manual one"*

### Key Takeaways Extracted:
1. **Non-Interactive Headless CLI Commands**:
   - **Claude Code**: `CLAUDE_MODEL="claude-opus-5-5" claude -p "$PROMPT" --dangerously-skip-permissions`
   - **Antigravity CLI (`agy`)**: `agy -p "$PROMPT" --model gemini-3.8-flash --dangerously-skip-permissions` and `agy -p "$PROMPT" --model claude-opus-5-5 --dangerously-skip-permissions`
2. **Automated Leaderboard Aggregation**:
   - Output to `.jsonl` (`results.jsonl`) and summarize `pass_rate`, `avg_latency_sec`, `cprt`, and `diff_churn` grouped by `(tool, model)`.
