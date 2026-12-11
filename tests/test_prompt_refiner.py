"""Tests for v1.5.0 Layer 2 isolated prompt refiner and verification gate."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from swe_ai_bench.refiner import (
    REQUIRED_PROMPT_SECTIONS,
    GateResult,
    RefineConfig,
    RefineSummary,
    TaskPromptRefiner,
    TaskRefineResult,
    _CODE_TOKEN_RE,
    build_refinement_prompt,
    extract_gt_body_shingles,
    extract_private_symbols_from_diff,
    extract_public_contracts_from_diff,
    extract_synthesized_markdown,
    filter_test_code_diff,
    validate_refine_config,
    verify_synthesized_prompt,
)


def _make_task_dir(
    tasks_dir: Path,
    task_id: str,
    *,
    prompt: str = "# Raw Task\n\n## Problem Context\nImplement feature.\n",
    meta: dict | str | None = None,
    test_diff: str | None = None,
    eval_diff: str | None = None,
    gt_diff: str | None = None,
    raw_prompt: str | None = None,
    rejected_prompt: str | None = None,
) -> Path:
    tdir = tasks_dir / task_id
    tdir.mkdir(parents=True, exist_ok=True)
    (tdir / "prompt.md").write_text(prompt, encoding="utf-8")
    if meta is not None:
        if isinstance(meta, str):
            (tdir / "meta.json").write_text(meta, encoding="utf-8")
        else:
            (tdir / "meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    if test_diff is not None:
        (tdir / "test_patch.diff").write_text(test_diff, encoding="utf-8")
    if eval_diff is not None:
        (tdir / "eval_patch.diff").write_text(eval_diff, encoding="utf-8")
    if gt_diff is not None:
        (tdir / "ground_truth.diff").write_text(gt_diff, encoding="utf-8")
    if raw_prompt is not None:
        (tdir / "prompt.raw.md").write_text(raw_prompt, encoding="utf-8")
    if rejected_prompt is not None:
        (tdir / "prompt.rejected.md").write_text(rejected_prompt, encoding="utf-8")
    return tdir


class TestRefineConfigAndValidation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_refiner_cfg_"))
        self.tasks_dir = self.tmp_dir / "tasks"
        self.tasks_dir.mkdir()
        _make_task_dir(self.tasks_dir, "TASK-002")
        _make_task_dir(self.tasks_dir, "TASK-001")
        # Non-task helper dir lacking prompt.md must be ignored
        (self.tasks_dir / "notes").mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_required_sections_and_dataclasses_match_spec(self) -> None:
        self.assertEqual(
            REQUIRED_PROMPT_SECTIONS,
            (
                "## Problem Context",
                "## Requirements",
                "## Public API & CLI Contracts",
                "## Edge Cases",
                "## Acceptance Criteria",
                "## Target Scope",
            ),
        )
        self.assertIsNotNone(_CODE_TOKEN_RE.findall("if x != 0 { return y }"))

        gate = GateResult(
            passed=False,
            leakage_violations=("leakage:a",),
            structure_violations=("structure:b",),
            coverage_violations=("coverage:c",),
        )
        self.assertEqual(gate.all_violations, ("leakage:a", "structure:b", "coverage:c"))

        summary = RefineSummary(
            tasks_dir=self.tasks_dir,
            tool="antigravity",
            model="gemini-4-neon-medium",
            results=[
                TaskRefineResult("TASK-001", "refined", 1, "ready", ()),
                TaskRefineResult("TASK-002", "skipped", 0, "ready", ()),
                TaskRefineResult("TASK-003", "failed", 2, "needs_review", ("structure:missing",), "err"),
                TaskRefineResult("TASK-004", "dry_run", 0, "needs_review", ()),
            ],
        )
        self.assertEqual(summary.refined_count, 1)
        self.assertEqual(summary.skipped_count, 1)
        self.assertEqual(summary.failed_count, 1)
        self.assertEqual(summary.attempted_count, 2)

    def test_validate_discovers_sorted_task_dirs_and_validates_bounds(self) -> None:
        cfg = RefineConfig(tool="antigravity", model="gemini-4-neon-medium")
        found = validate_refine_config(cfg, self.tasks_dir)
        self.assertEqual([p.name for p in found], ["TASK-001", "TASK-002"])

        with self.assertRaises(FileNotFoundError):
            validate_refine_config(cfg, self.tmp_dir / "missing")

        not_a_dir = self.tmp_dir / "file.txt"
        not_a_dir.write_text("hi", encoding="utf-8")
        with self.assertRaises(ValueError):
            validate_refine_config(cfg, not_a_dir)

        for bad_timeout in (0, -5, 86401):
            with self.assertRaises(ValueError):
                validate_refine_config(
                    RefineConfig(tool="antigravity", model="m", timeout_seconds=bad_timeout),
                    self.tasks_dir,
                )

        for bad_retries in (-1, 4, 10):
            with self.assertRaises(ValueError):
                validate_refine_config(
                    RefineConfig(tool="antigravity", model="m", max_retries=bad_retries),
                    self.tasks_dir,
                )

        # Boundary values 0 and 3 retries, 1 and 86400 timeout must succeed
        validate_refine_config(
            RefineConfig(tool="antigravity", model="m", timeout_seconds=1, max_retries=0),
            self.tasks_dir,
        )
        validate_refine_config(
            RefineConfig(tool="antigravity", model="m", timeout_seconds=86400, max_retries=3),
            self.tasks_dir,
        )

    def test_validate_rejects_missing_model_mutually_exclusive_and_bad_tool_even_in_dry_run(self) -> None:
        # Missing model rejected when not dry_run
        with self.assertRaises(ValueError):
            validate_refine_config(RefineConfig(tool="antigravity", model=""), self.tasks_dir)
        # Model > 128 chars rejected
        with self.assertRaises(ValueError):
            validate_refine_config(RefineConfig(tool="antigravity", model="x" * 129), self.tasks_dir)
        # Missing model allowed in dry_run when tool is valid
        found = validate_refine_config(
            RefineConfig(tool="antigravity", model="", dry_run=True), self.tasks_dir
        )
        self.assertEqual(len(found), 2)

        # Unsupported tool MUST fail even under dry_run
        with self.assertRaises(ValueError):
            validate_refine_config(
                RefineConfig(tool="unknown-tool", model="", dry_run=True), self.tasks_dir
            )

        # Mutually exclusive command_template and argv rejected
        with self.assertRaises(ValueError):
            validate_refine_config(
                RefineConfig(
                    tool="custom",
                    model="m",
                    command_template="echo {prompt}",
                    argv=("echo", "{prompt}"),
                ),
                self.tasks_dir,
            )

        # Malformed command_template rejected even under dry_run
        with self.assertRaises(ValueError):
            validate_refine_config(
                RefineConfig(
                    tool="custom",
                    model="",
                    command_template="echo 'unterminated",
                    dry_run=True,
                ),
                self.tasks_dir,
            )

    def test_validate_rejects_task_id_traversal_symlinks_and_missing_tasks(self) -> None:
        for bad_id in ("../escape", "sub/TASK-001", "sub\\TASK-001", "TASK\x001", "..", ".", ""):
            with self.assertRaises(ValueError):
                validate_refine_config(
                    RefineConfig(tool="antigravity", model="m", task_ids=(bad_id,)),
                    self.tasks_dir,
                )

        # Non-existent task_id
        with self.assertRaises(ValueError):
            validate_refine_config(
                RefineConfig(tool="antigravity", model="m", task_ids=("TASK-999",)),
                self.tasks_dir,
            )

        # Symlink escaping tasks_dir must be rejected
        outside = self.tmp_dir / "outside_task"
        outside.mkdir()
        (outside / "prompt.md").write_text("# Outside\n", encoding="utf-8")
        escape_link = self.tasks_dir / "TASK-ESCAPE"
        os.symlink(outside, escape_link)
        with self.assertRaises(ValueError):
            validate_refine_config(
                RefineConfig(tool="antigravity", model="m", task_ids=("TASK-ESCAPE",)),
                self.tasks_dir,
            )

        # Valid explicit task_ids returned sorted
        selected = validate_refine_config(
            RefineConfig(tool="antigravity", model="m", task_ids=("TASK-002", "TASK-001")),
            self.tasks_dir,
        )
        self.assertEqual([p.name for p in selected], ["TASK-001", "TASK-002"])


class TestDiffExtractorsAndShingles(unittest.TestCase):
    def test_filter_test_code_diff_excludes_test_support_fixtures(self) -> None:
        mixed_diff = (
            "diff --git a/tests/fixtures/sample.json b/tests/fixtures/sample.json\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            "+++ b/tests/fixtures/sample.json\n"
            "@@ -0,0 +1,3 @@\n"
            '+{"flag": "--fixture-only", "msg": "fixture noise phrase"}\n'
            "diff --git a/pkg/cli/models_test.go b/pkg/cli/models_test.go\n"
            "--- a/pkg/cli/models_test.go\n"
            "+++ b/pkg/cli/models_test.go\n"
            "@@ -10,0 +11,4 @@\n"
            "+func TestModelsCLI(t *testing.T) {\n"
            '+    out := Run("--check=false")\n'
            '+    if !strings.Contains(out, "configured (not probed)") { t.Fatal("fail") }\n'
            "+}\n"
        )
        filtered = filter_test_code_diff(mixed_diff)
        self.assertIn("models_test.go", filtered)
        self.assertIn("--check=false", filtered)
        self.assertNotIn("sample.json", filtered)
        self.assertNotIn("--fixture-only", filtered)
        self.assertNotIn("fixture noise phrase", filtered)

    def test_extract_public_contracts_polyglot_docs_no_bodies_no_privates(self) -> None:
        gt_diff = (
            "diff --git a/pkg/cli/models.go b/pkg/cli/models.go\n"
            "--- a/pkg/cli/models.go\n"
            "+++ b/pkg/cli/models.go\n"
            "@@ -1,2 +1,22 @@\n"
            " package cli\n"
            "+// ListConfiguredModels returns configured models without probing endpoints. Extra details here.\n"
            "+func ListConfiguredModels(cfg Config) []Model {\n"
            "+    secret := resolveDefaultEndpoint(cfg)\n"
            "+    return []Model{{Name: secret}}\n"
            "+}\n"
            "+func resolveDefaultEndpoint(cfg Config) string {\n"
            '+    return "SUPER_SECRET_INTERNAL"\n'
            "+}\n"
            "+const (\n"
            "+    // DefaultTimeout controls request wait budget.\n"
            '+    DefaultTimeout = 42\n'
            "+)\n"
            "+type ModelInfo struct {\n"
            '+    Configured bool `json:"configured"`\n'
            "+}\n"
            "diff --git a/src/app/policy.py b/src/app/policy.py\n"
            "--- a/src/app/policy.py\n"
            "+++ b/src/app/policy.py\n"
            "@@ -1,0 +1,16 @@\n"
            '+SECRET_API_TOKEN = "do-not-leak-rhs"\n'
            "+MAX_RETRY_LIMIT: int = 9\n"
            "+class Mode(Enum):\n"
            '+    STRICT = "strict"\n'
            "+class PolicyConfig:\n"
            '+    """Holds runtime policy settings. Second sentence ignored."""\n'
            "+    strict_mode: bool = True\n"
            "+def _private_helper(raw: str) -> str:\n"
            "+    return raw.strip()\n"
            "+def evaluate_policy(mode: Mode) -> bool:\n"
            '+    """Evaluate whether the given mode enforces strict checks."""\n'
            "+    return _private_helper(mode.value) == 'strict'\n"
            "diff --git a/src/web/client.ts b/src/web/client.ts\n"
            "--- a/src/web/client.ts\n"
            "+++ b/src/web/client.ts\n"
            "@@ -1,0 +1,8 @@\n"
            "+// FetchModels lists remote models.\n"
            "+export async function fetchModels(baseUrl: string): Promise<string[]> {\n"
            "+    return [baseUrl];\n"
            "+}\n"
            "+function internalHelperFn(x: string): string { return x; }\n"
            "diff --git a/src/core/lib.rs b/src/core/lib.rs\n"
            "--- a/src/core/lib.rs\n"
            "+++ b/src/core/lib.rs\n"
            "@@ -1,0 +1,6 @@\n"
            "+/// Compute deterministic hash.\n"
            "+pub fn compute_hash(input: &str) -> u64 {\n"
            "+    input.len() as u64\n"
            "+}\n"
            "diff --git a/src/main/java/App.java b/src/main/java/App.java\n"
            "--- a/src/main/java/App.java\n"
            "+++ b/src/main/java/App.java\n"
            "@@ -1,0 +1,4 @@\n"
            '+public static final int MAX_ITEMS = 999;\n'
        )
        test_diff = (
            "diff --git a/tests/fixtures/data.json b/tests/fixtures/data.json\n"
            "--- /dev/null\n"
            "+++ b/tests/fixtures/data.json\n"
            "@@ -0,0 +1,1 @@\n"
            '+"SECRET_API_TOKEN"\n'
            "diff --git a/pkg/cli/models_test.go b/pkg/cli/models_test.go\n"
            "--- a/pkg/cli/models_test.go\n"
            "+++ b/pkg/cli/models_test.go\n"
            "@@ -1,0 +1,10 @@\n"
            "+func TestContracts(t *testing.T) {\n"
            "+    _ = ListConfiguredModels(cfg)\n"
            "+    _ = DefaultTimeout\n"
            "+    _ = ModelInfo{Configured: true}\n"
            "+}\n"
            "diff --git a/tests/test_policy.py b/tests/test_policy.py\n"
            "--- a/tests/test_policy.py\n"
            "+++ b/tests/test_policy.py\n"
            "@@ -1,0 +1,10 @@\n"
            "+def test_policy():\n"
            "+    assert evaluate_policy(Mode.STRICT)\n"
            "+    assert PolicyConfig.strict_mode and MAX_RETRY_LIMIT == 9\n"
            "+    _ = fetchModels\n"
            "+    _ = compute_hash\n"
            "+    _ = MAX_ITEMS\n"
        )
        sigs, names = extract_public_contracts_from_diff(gt_diff, test_diff)
        joined = "\n".join(sigs)

        # Exported symbols cross-referenced with test_code_diff must be present
        for expected_sym in (
            "ListConfiguredModels",
            "DefaultTimeout",
            "ModelInfo",
            "Configured",
            "MAX_RETRY_LIMIT",
            "Mode",
            "STRICT",
            "PolicyConfig",
            "strict_mode",
            "evaluate_policy",
            "fetchModels",
            "compute_hash",
            "MAX_ITEMS",
        ):
            self.assertIn(expected_sym, names)

        # Single-sentence doc-comments preserved
        self.assertIn("returns configured models without probing endpoints.", joined)
        self.assertNotIn("Extra details here.", joined)
        self.assertIn("controls request wait budget.", joined)
        self.assertIn("Evaluate whether the given mode enforces strict checks.", joined)
        self.assertIn('`json:"configured"`', joined)

        # RHS values, bodies, private helpers, and fixture-only symbols MUST NOT leak
        self.assertNotIn("SUPER_SECRET_INTERNAL", joined)
        self.assertNotIn("resolveDefaultEndpoint", joined)
        self.assertNotIn("_private_helper", joined)
        self.assertNotIn("internalHelperFn", joined)
        self.assertNotIn("do-not-leak-rhs", joined)
        self.assertNotIn("SECRET_API_TOKEN", names)
        self.assertNotIn("= 42", joined)
        self.assertNotIn("= 999", joined)

    def test_extract_private_symbols_respects_language_shapes_and_exclusions(self) -> None:
        gt_diff = (
            "diff --git a/pkg/cli/models.go b/pkg/cli/models.go\n"
            "--- a/pkg/cli/models.go\n"
            "+++ b/pkg/cli/models.go\n"
            "@@ -1,0 +1,12 @@\n"
            "+func resolveDefaultEndpoint(cfg Config) string { return \"\" }\n"
            "+func (c *Client) buildCacheKey(id string) string { return id }\n"
            "+type internalStore struct{}\n"
            "+const retry_limit_cap = 3\n"
            "+var alreadyInBaseline = 1\n"
            "+var mentionedInTest = 2\n"
            "+func main() {}\n"
            "+func init() {}\n"
            "+func count() int { return 0 }\n"
            "+func PublicExport() {}\n"
            "diff --git a/src/mod.py b/src/mod.py\n"
            "--- a/src/mod.py\n"
            "+++ b/src/mod.py\n"
            "@@ -1,0 +1,8 @@\n"
            "+def _compute_internal(x):\n"
            "+    return x\n"
            "+def __init__(self):\n"
            "+    pass\n"
            "+def _ok():\n"
            "+    return 1\n"
            "+class _SecretCache:\n"
            "+    pass\n"
            "diff --git a/src/web/client.ts b/src/web/client.ts\n"
            "--- a/src/web/client.ts\n"
            "+++ b/src/web/client.ts\n"
            "@@ -1,0 +1,5 @@\n"
            "+function formatPayload(x: string) { return x; }\n"
            "+export function publicApi() {}\n"
            "+class C {\n"
            "+  private buildHeaders() {}\n"
            "+}\n"
            "diff --git a/src/core/lib.rs b/src/core/lib.rs\n"
            "--- a/src/core/lib.rs\n"
            "+++ b/src/core/lib.rs\n"
            "@@ -1,0 +1,3 @@\n"
            "+fn parse_internal_state() {}\n"
            "+pub fn public_fn() {}\n"
            "diff --git a/src/App.java b/src/App.java\n"
            "--- a/src/App.java\n"
            "+++ b/src/App.java\n"
            "@@ -1,0 +1,3 @@\n"
            "+    private String buildSignature(int x) { return \"\"; }\n"
            "+    public String getPublic() { return \"\"; }\n"
        )
        baseline = "Mention alreadyInBaseline explicitly in commit."
        test_diff = "+assert mentionedInTest == 2\n"

        priv = extract_private_symbols_from_diff(gt_diff, baseline, test_diff)
        for expected in (
            "resolveDefaultEndpoint",
            "buildCacheKey",
            "internalStore",
            "retry_limit_cap",
            "_compute_internal",
            "_SecretCache",
            "formatPayload",
            "buildHeaders",
            "parse_internal_state",
            "buildSignature",
        ):
            self.assertIn(expected, priv)

        for excluded in (
            "alreadyInBaseline",
            "mentionedInTest",
            "main",
            "init",
            "count",
            "PublicExport",
            "__init__",
            "_ok",
            "publicApi",
            "public_fn",
            "getPublic",
        ):
            self.assertNotIn(excluded, priv)

    def test_extract_gt_body_shingles_excludes_headers_test_diff_and_baseline(self) -> None:
        gt_diff = (
            "diff --git a/pkg/cli/models.go b/pkg/cli/models.go\n"
            "--- a/pkg/cli/models.go\n"
            "+++ b/pkg/cli/models.go\n"
            "@@ -1,0 +1,10 @@\n"
            "+import \"fmt\"\n"
            "+// comment line that should be skipped completely here\n"
            "+func ListConfiguredModels(cfg Config) []Model {\n"
            "+    if cfg.RetryBudget <= 0 { cfg.RetryBudget = 3 }\n"
            "+    if cfg.SharedFlag == true { return nil }\n"
            "+    if cfg.BaselineCheck != false { return nil }\n"
            "+    return buildResult(cfg.RetryBudget)\n"
            "+}\n"
        )
        test_diff = (
            "diff --git a/pkg/cli/models_test.go b/pkg/cli/models_test.go\n"
            "--- a/pkg/cli/models_test.go\n"
            "+++ b/pkg/cli/models_test.go\n"
            "@@ -1,0 +1,3 @@\n"
            "+    if cfg.SharedFlag == true { return nil }\n"
        )
        baseline = "Handle edge case: if cfg.BaselineCheck != false { return nil }"

        shingles = extract_gt_body_shingles(gt_diff, test_diff, baseline_prompt=baseline, shingle_size=6)
        self.assertIn(("if", "cfg", ".", "RetryBudget", "<=", "0"), shingles)
        # Shingles from test_diff and baseline_prompt must be subtracted
        self.assertNotIn(("if", "cfg", ".", "SharedFlag", "==", "true"), shingles)
        self.assertNotIn(("if", "cfg", ".", "BaselineCheck", "!=", "false"), shingles)
        # Declaration header line must not appear as a body shingle
        self.assertNotIn(("func", "ListConfiguredModels", "(", "cfg", "Config", ")"), shingles)

    def test_extract_gt_body_shingles_ignores_multiline_headers_docstrings_comments_and_structs(self) -> None:
        # 1. Multi-line Python def header + PEP 257 docstring + dataclass fields + real body
        py_gt_diff = (
            "diff --git a/src/app/policy.py b/src/app/policy.py\n"
            "--- a/src/app/policy.py\n"
            "+++ b/src/app/policy.py\n"
            "@@ -1,0 +1,22 @@\n"
            "+from typing import (\n"
            "+    Any,\n"
            "+    Sequence,\n"
            "+)\n"
            "+class PolicyConfig:\n"
            '+    """\n'
            "+    Holds runtime policy settings for deterministic validation across modes.\n"
            '+    """\n'
            "+    strict_mode: bool = True\n"
            "+    max_attempts: int = 3\n"
            "+    fallback_label: str = \"default\"\n"
            "+def evaluate_policy(\n"
            "+    mode_name: str,\n"
            "+    config: PolicyConfig,\n"
            "+    extra_flags: Sequence[str],\n"
            "+) -> bool:\n"
            '+    """\n'
            "+    Evaluate whether the given mode enforces strict policy checks deterministically.\n"
            '+    """\n'
            "+    if config.strict_mode and len(extra_flags) > config.max_attempts:\n"
            "+        return False\n"
            "+    return mode_name.strip() == 'strict'\n"
        )
        py_test_diff = (
            "diff --git a/tests/test_policy.py b/tests/test_policy.py\n"
            "--- a/tests/test_policy.py\n"
            "+++ b/tests/test_policy.py\n"
            "@@ -1,0 +1,4 @@\n"
            "+def test_eval():\n"
            "+    assert evaluate_policy('strict', PolicyConfig(), []) is True\n"
        )
        py_shingles = extract_gt_body_shingles(py_gt_diff, py_test_diff, shingle_size=6)
        # True function body shingle MUST still be extracted
        self.assertIn(("if", "config", ".", "strict_mode", "and", "len"), py_shingles)
        # Docstring prose, multi-line def header params, and dataclass fields MUST NOT leak into shingles
        for non_body_text in (
            "Evaluate whether the given mode enforces strict policy checks deterministically.",
            "Holds runtime policy settings for deterministic validation across modes.",
            "mode_name: str, config: PolicyConfig, extra_flags: Sequence[str]",
            "strict_mode: bool = True max_attempts: int = 3",
        ):
            toks = _CODE_TOKEN_RE.findall(non_body_text)
            for idx in range(len(toks) - 5):
                self.assertNotIn(tuple(toks[idx : idx + 6]), py_shingles)

        # Clean 6-section prompt echoing extract_public_contracts_from_diff() must pass gate cleanly
        sigs, names = extract_public_contracts_from_diff(py_gt_diff, py_test_diff)
        clean_py_prompt = (
            "# Enforce Deterministic Strict Policy Evaluation\n\n"
            "## Problem Context\n"
            "The policy engine needs a deterministic entry point that checks strict mode settings.\n\n"
            "## Requirements\n"
            "- Evaluate whether the given mode enforces strict policy checks deterministically.\n"
            "- Return false when strict mode is enabled and flag count exceeds the configured attempt cap.\n\n"
            "## Public API & CLI Contracts\n"
            + "\n".join(f"- `{s}`" for s in sigs)
            + "\n\n"
            "## Edge Cases\n"
            "- Handle leading and trailing whitespace around mode names cleanly.\n\n"
            "## Acceptance Criteria\n"
            "- Strict mode returns true for valid strict inputs and false when limits are exceeded.\n\n"
            "## Target Scope\n"
            "- `src/app` (policy evaluation module).\n"
        )
        gate_py = verify_synthesized_prompt(
            clean_py_prompt,
            test_diff=py_test_diff,
            gt_diff=py_gt_diff,
            baseline_prompt="",
            required_symbols=names,
            required_flags=[],
            required_literals=[],
        )
        self.assertTrue(gate_py.passed, msg=f"Unexpected false-positive violations: {gate_py.all_violations}")

        # 2. Go /* ... */ block comment (no leading *), multi-line func header, struct, and const group
        go_gt_diff = (
            "diff --git a/pkg/cli/models.go b/pkg/cli/models.go\n"
            "--- a/pkg/cli/models.go\n"
            "+++ b/pkg/cli/models.go\n"
            "@@ -1,0 +1,24 @@\n"
            "+/*\n"
            "+ListConfiguredModels returns all locally configured models without network probes.\n"
            "+*/\n"
            "+type ModelInfo struct {\n"
            '+    Name string `json:"name"`\n'
            '+    Provider string `json:"provider"`\n'
            '+    Configured bool `json:"configured"`\n'
            "+}\n"
            "+const (\n"
            "+    DefaultRetryLimit int = 3\n"
            "+    DefaultTimeoutSec int = 30\n"
            "+)\n"
            "+func ListConfiguredModels(\n"
            "+    ctx context.Context,\n"
            "+    cfg Config,\n"
            "+    includeHidden bool,\n"
            "+) ([]ModelInfo, error) {\n"
            "+    if cfg.SkipRemoteProbe && cfg.MaxIdle > 5 { return nil, nil }\n"
            "+    return nil, nil\n"
            "+}\n"
        )
        go_shingles = extract_gt_body_shingles(go_gt_diff, "", shingle_size=6)
        self.assertIn(("if", "cfg", ".", "SkipRemoteProbe", "&&", "cfg"), go_shingles)
        for non_body_text in (
            "ListConfiguredModels returns all locally configured models without network probes.",
            "Name string Provider string Configured bool",
            "ctx context.Context, cfg Config, includeHidden bool",
            "DefaultRetryLimit int = 3 DefaultTimeoutSec int = 30",
        ):
            toks = _CODE_TOKEN_RE.findall(non_body_text)
            for idx in range(len(toks) - 5):
                self.assertNotIn(tuple(toks[idx : idx + 6]), go_shingles)

        # Struct-only diff with zero function bodies must yield zero body shingles
        struct_only_diff = (
            "diff --git a/pkg/cli/types.go b/pkg/cli/types.go\n"
            "--- a/pkg/cli/types.go\n"
            "+++ b/pkg/cli/types.go\n"
            "@@ -1,2 +1,6 @@\n"
            " type ExistingModel struct {\n"
            '+    Endpoint string `json:"endpoint"`\n'
            '+    Region string `json:"region"`\n'
            '+    Configured bool `json:"configured"`\n'
            " }\n"
        )
        self.assertEqual(extract_gt_body_shingles(struct_only_diff, "", shingle_size=6), set())


def _valid_six_section_prompt(
    *,
    extra_body: str = "",
    include_symbol: bool = True,
    include_flag: bool = True,
    include_literal: bool = True,
    include_version: bool = True,
) -> str:
    sym_text = "`ListConfiguredModels`" if include_symbol else "the listing function"
    flag_text = "`--check=false`" if include_flag else "the check toggle"
    lit_text = "Configured (Not Probed)" if include_literal else "already set up"
    ver_text = "`v1.5.0`" if include_version else "the latest version"
    return (
        "# List Configured Models Without Probing\n\n"
        "## Problem Context\n"
        "Users need to inspect locally configured models without triggering live network probes. "
        "Running in offline or sandboxed environments must return deterministic status labels.\n\n"
        "## Requirements\n"
        f"- Return status text `{lit_text}` when endpoint checks are disabled.\n"
        f"- Report protocol schema version {ver_text} in structured responses.\n"
        f"{extra_body}\n"
        "## Public API & CLI Contracts\n"
        f"- Expose {sym_text} returning all configured model records.\n"
        f"- Support the CLI flag {flag_text} to skip live probing.\n\n"
        "## Edge Cases\n"
        "- Handle empty configuration slices cleanly without raising errors or returning nil slices.\n\n"
        "## Acceptance Criteria\n"
        f"- Invoking the CLI with {flag_text} displays `{lit_text}` and version {ver_text} for each entry.\n\n"
        "## Target Scope\n"
        "- `pkg/cli` (configuration and CLI model listing implementation).\n"
    )


class TestPromptBuilderExtractionAndGate(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_refiner_gate_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_build_refinement_prompt_includes_contracts_and_optional_retry_feedback(self) -> None:
        prompt1 = build_refinement_prompt(
            baseline_prompt="# Fix models command\n\nShort subject only.",
            meta={"title": "Fix models", "category": "feature", "difficulty": "Medium"},
            target_dirs=["pkg/cli"],
            test_code_diff="+func TestModels(t *testing.T) {}\n",
            public_contracts=["func ListConfiguredModels(cfg Config) []Model: Lists models."],
            required_flags=["--check=false"],
            required_literals=["configured (not probed)"],
        )
        for sec in REQUIRED_PROMPT_SECTIONS:
            self.assertIn(sec, prompt1)
        self.assertIn("pkg/cli", prompt1)
        self.assertIn("ListConfiguredModels", prompt1)
        self.assertIn("--check=false", prompt1)
        self.assertIn("configured (not probed)", prompt1)
        self.assertNotIn("Previous Draft Validation Feedback", prompt1)

        prompt2 = build_refinement_prompt(
            baseline_prompt="# Fix models command",
            meta={},
            target_dirs=["pkg/cli"],
            test_code_diff="",
            public_contracts=[],
            required_flags=["--check=false"],
            required_literals=[],
            prior_violations=("coverage:missing_cli_flag: --check=false",),
        )
        self.assertIn("## Previous Draft Validation Feedback", prompt2)
        self.assertIn("coverage:missing_cli_flag: --check=false", prompt2)

    def test_extract_synthesized_markdown_across_all_formats(self) -> None:
        md_body = "# Title\n\n## Problem Context\nDetails.\n```go\nfunc X() {}\n```\n"

        # 1. Single compact JSON with outer fence
        wrapped = f"```markdown\n{md_body}```"
        out1 = extract_synthesized_markdown(json.dumps({"result": wrapped}))
        self.assertEqual(out1, md_body)

        # 2. Nested message.content array skipping thinking block
        nested_payload = json.dumps(
            {
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "thinking": "internal thoughts mentioning cli_test.go"},
                        {"type": "text", "text": md_body},
                    ],
                }
            },
            indent=2,
        )
        self.assertEqual(extract_synthesized_markdown(nested_payload), md_body)

        # 3. Empty JSON with safe conversation_id resolving brain transcript
        brain_dir = self.tmp_dir / "brain"
        conv_logs = brain_dir / "conv-safe-123" / ".system_generated" / "logs"
        conv_logs.mkdir(parents=True)
        (conv_logs / "transcript.jsonl").write_text(
            json.dumps({"type": "PLANNER_RESPONSE", "content": "Early draft"}) + "\n"
            + json.dumps({"type": "USER_INPUT", "content": "Ignored user msg"}) + "\n"
            + json.dumps({"type": "PLANNER_RESPONSE", "content": wrapped}) + "\n",
            encoding="utf-8",
        )
        old_env = os.environ.get("ANTIGRAVITY_BRAIN_DIR")
        os.environ["ANTIGRAVITY_BRAIN_DIR"] = str(brain_dir)
        try:
            self.assertEqual(
                extract_synthesized_markdown(json.dumps({"conversation_id": "conv-safe-123", "response": ""})),
                md_body,
            )
            # Unsafe traversal conversation_id must NOT resolve
            self.assertEqual(
                extract_synthesized_markdown(json.dumps({"conversation_id": "../../etc/passwd", "response": ""})),
                "",
            )
        finally:
            if old_env is None:
                os.environ.pop("ANTIGRAVITY_BRAIN_DIR", None)
            else:
                os.environ["ANTIGRAVITY_BRAIN_DIR"] = old_env

        # 4. JSONL stream selects LAST non-reasoning agent_message and skips reasoning
        jsonl = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "t1"}),
                json.dumps({"type": "item.completed", "item": {"type": "reasoning", "text": "Think 1"}}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Draft 1"}}),
                json.dumps({"type": "item.completed", "item": {"type": "reasoning", "text": "Think 2"}}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": md_body}}),
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10}}),
            ]
        )
        self.assertEqual(extract_synthesized_markdown(jsonl), md_body)

        # Reasoning-only JSONL returns empty (never raw JSON)
        reasoning_only = json.dumps({"type": "item.completed", "item": {"type": "reasoning", "text": "Only think"}})
        self.assertEqual(extract_synthesized_markdown(reasoning_only), "")

        # 5. Explicit transcript_path fallback picks final PLANNER_RESPONSE
        tpath = self.tmp_dir / "direct_transcript.jsonl"
        tpath.write_text(
            json.dumps({"type": "PLANNER_RESPONSE", "content": "First"}) + "\n"
            + json.dumps({"type": "PLANNER_RESPONSE", "content": md_body}) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(extract_synthesized_markdown("", transcript_path=tpath), md_body)

        # 6. Plain text with outer fence unwrapped and trailing newline normalized
        self.assertEqual(extract_synthesized_markdown(f"```md\n{md_body.rstrip()}\n```"), md_body)
        # Plain text containing a JSON snippet inside a code block must stay plain text
        md_with_json = "# Title\n\n## Problem Context\nExample:\n```json\n{\"a\": 1}\n```\n"
        self.assertEqual(extract_synthesized_markdown(md_with_json), md_with_json)

        # 7. JSONL stream preceded by a plain warning line still extracts final agent_message
        noisy_jsonl = (
            "Warning: telemetry offline\n"
            + json.dumps({"type": "item.completed", "item": {"type": "reasoning", "text": "skip"}})
            + "\n"
            + json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": md_body}})
        )
        self.assertEqual(extract_synthesized_markdown(noisy_jsonl), md_body)

    def test_verify_edge_cases_windows_path_too_long_rust_test_and_context_structs(self) -> None:
        # Context-opened struct/interface/rust_struct fields + single-line closed struct
        gt_diff = (
            "diff --git a/pkg/types.go b/pkg/types.go\n"
            "--- a/pkg/types.go\n"
            "+++ b/pkg/types.go\n"
            "@@ -1,3 +1,5 @@\n"
            " type EmptyMarker struct {}\n"
            " type Config struct {\n"
            "+    DryRun bool\n"
            " }\n"
            "diff --git a/src/types.ts b/src/types.ts\n"
            "--- a/src/types.ts\n"
            "+++ b/src/types.ts\n"
            "@@ -1,2 +1,3 @@\n"
            " export interface ClientOpts {\n"
            "+  readonly retryCap?: number;\n"
            " }\n"
            "diff --git a/src/lib.rs b/src/lib.rs\n"
            "--- a/src/lib.rs\n"
            "+++ b/src/lib.rs\n"
            "@@ -1,2 +1,3 @@\n"
            " pub struct RunnerOpts {\n"
            "+    pub strict_mode: bool,\n"
            " }\n"
        )
        test_diff = (
            "diff --git a/src/lib_test.rs b/src/lib_test.rs\n"
            "--- a/src/lib_test.rs\n"
            "+++ b/src/lib_test.rs\n"
            "@@ -1,0 +1,6 @@\n"
            "+#[test]\n"
            "+fn checks_runner_strict_contract() {\n"
            "+    let _ = (DryRun, retryCap, strict_mode);\n"
            "+}\n"
        )
        sigs, names = extract_public_contracts_from_diff(gt_diff, test_diff)
        self.assertEqual(names, ["DryRun", "retryCap", "strict_mode"])
        self.assertIn("type Config struct: DryRun bool", sigs)
        self.assertIn("interface ClientOpts: readonly retryCap?: number", sigs)
        self.assertIn("pub struct RunnerOpts: pub strict_mode: bool", sigs)

        # Windows home path, Rust #[test] fn leakage, and > 24000 char too_long violation
        huge_leaky = _valid_six_section_prompt(
            extra_body=(
                "- Fails check checks_runner_strict_contract on C:\\Users\\alice\\repo\\main.go.\n"
                + ("A" * 24100)
            )
        )
        res = verify_synthesized_prompt(
            huge_leaky,
            test_diff=test_diff,
            gt_diff=gt_diff,
            baseline_prompt="",
            required_symbols=[],
            required_flags=[],
            required_literals=[],
        )
        self.assertFalse(res.passed)
        leak_txt = "\n".join(res.leakage_violations)
        struct_txt = "\n".join(res.structure_violations)
        self.assertIn("checks_runner_strict_contract", leak_txt)
        self.assertIn("local_path", leak_txt)
        self.assertIn("too_long", struct_txt)

    def test_verify_synthesized_prompt_happy_path_and_all_three_gates(self) -> None:
        gt_diff = (
            "diff --git a/pkg/cli/models.go b/pkg/cli/models.go\n"
            "--- a/pkg/cli/models.go\n"
            "+++ b/pkg/cli/models.go\n"
            "@@ -1,0 +1,8 @@\n"
            "+func ListConfiguredModels(cfg Config) []Model {\n"
            "+    if cfg.SkipRemoteProbe && cfg.MaxIdle > 5 { return resolveDefaultEndpoint(cfg) }\n"
            "+    return nil\n"
            "+}\n"
            "+func resolveDefaultEndpoint(cfg Config) []Model { return nil }\n"
        )
        test_diff = (
            "diff --git a/pkg/cli/cli_test.go b/pkg/cli/cli_test.go\n"
            "--- a/pkg/cli/cli_test.go\n"
            "+++ b/pkg/cli/cli_test.go\n"
            "@@ -1,0 +1,5 @@\n"
            "+func TestModelsCLI(t *testing.T) {\n"
            '+    out := Run("--check=false")\n'
            '+    assert(strings.Contains(out, "configured (not probed)") && strings.Contains(out, "v1.5.0"))\n'
            "+}\n"
        )
        baseline = "# Add configured models listing"

        # Clean valid prompt passes all gates (including safe .gitignore / .github mentions)
        clean = _valid_six_section_prompt(extra_body="- Respect `.gitignore` rules and `.github` config.")
        res_ok = verify_synthesized_prompt(
            clean,
            test_diff=test_diff,
            gt_diff=gt_diff,
            baseline_prompt=baseline,
            required_symbols=["ListConfiguredModels"],
            required_flags=["--check=false"],
            required_literals=["configured (not probed)", "v1.5.0"],
        )
        self.assertTrue(res_ok.passed, msg=f"Unexpected violations: {res_ok.all_violations}")
        self.assertEqual(res_ok.all_violations, ())

        # Leakage: test filename, test function, private helper, 6-token body shingle, workstation & .git path
        leaky = _valid_six_section_prompt(
            extra_body=(
                "- Mirrors `cli_test.go` and `TestModelsCLI` and `other_test.py`.\n"
                "- Calls `resolveDefaultEndpoint` internally.\n"
                "- Logic: `if cfg.SkipRemoteProbe && cfg.MaxIdle > 5 { return nil }`.\n"
                "- Seen at /Users/devuser/work/repo/file.go and .git/HEAD.\n"
            )
        )
        res_leak = verify_synthesized_prompt(
            leaky,
            test_diff=test_diff,
            gt_diff=gt_diff,
            baseline_prompt=baseline,
            required_symbols=["ListConfiguredModels"],
            required_flags=["--check=false"],
            required_literals=["configured (not probed)", "v1.5.0"],
        )
        self.assertFalse(res_leak.passed)
        leak_joined = "\n".join(res_leak.leakage_violations)
        self.assertIn("cli_test.go", leak_joined)
        self.assertIn("other_test.py", leak_joined)
        self.assertIn("TestModelsCLI", leak_joined)
        self.assertIn("resolveDefaultEndpoint", leak_joined)
        self.assertIn("gt_body_shingle", leak_joined)
        self.assertIn("local_path", leak_joined)

        # Structure: too short, missing H1, missing section, empty section
        bad_struct = "## Problem Context\nShort\n## Requirements\n   \n"
        res_struct = verify_synthesized_prompt(
            bad_struct,
            test_diff="",
            gt_diff="",
            baseline_prompt="",
            required_symbols=[],
            required_flags=[],
            required_literals=[],
        )
        self.assertFalse(res_struct.passed)
        struct_joined = "\n".join(res_struct.structure_violations)
        self.assertIn("too_short", struct_joined)
        self.assertIn("missing_h1_title", struct_joined)
        self.assertIn("## Acceptance Criteria", struct_joined)
        self.assertIn("empty_section", struct_joined)

        # Coverage: missing symbol, flag, phrase literal, and case-sensitive version mismatch (V1.5.0 != v1.5.0)
        missing_cov = _valid_six_section_prompt(
            include_symbol=False,
            include_flag=False,
            include_literal=False,
            include_version=False,
            extra_body="- Mentions ListConfiguredModelsExtra, --check=false-extra, and V1.5.0.",
        )
        res_cov = verify_synthesized_prompt(
            missing_cov,
            test_diff="",
            gt_diff="",
            baseline_prompt="",
            required_symbols=["ListConfiguredModels"],
            required_flags=["--check=false"],
            required_literals=["configured (not probed)", "v1.5.0"],
        )
        self.assertFalse(res_cov.passed)
        cov_joined = "\n".join(res_cov.coverage_violations)
        self.assertIn("ListConfiguredModels", cov_joined)
        self.assertIn("--check=false", cov_joined)
        self.assertIn("configured (not probed)", cov_joined)
        self.assertIn("v1.5.0", cov_joined)


class _RecordingFakeAdapter:
    """Boundary test double for BaseToolAdapter.execute() verifying isolation and call arguments."""

    def __init__(self, responses: list[dict]) -> None:
        self._responses = list(responses)
        self.calls: list[dict] = []

    def execute(
        self,
        worktree_path: Path,
        prompt: str,
        model: str,
        timeout_seconds: int = 300,
        extra_env: dict[str, str] | None = None,
        stream_progress: bool = True,
        brain_dir: Path | None = None,
        step_callback: object = None,
        concurrent_mode: bool = False,
    ) -> dict:
        entries = list(worktree_path.iterdir()) if worktree_path.is_dir() else ["<missing>"]
        self.calls.append(
            {
                "worktree_path": worktree_path,
                "worktree_exists": worktree_path.is_dir(),
                "worktree_entries": entries,
                "prompt": prompt,
                "model": model,
                "timeout_seconds": timeout_seconds,
                "extra_env": dict(extra_env or {}),
                "stream_progress": stream_progress,
                "concurrent_mode": concurrent_mode,
            }
        )
        return self._responses.pop(0)


class TestTaskPromptRefinerOrchestration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_refiner_orch_"))
        self.tasks_dir = self.tmp_dir / "tasks"
        self.tasks_dir.mkdir()
        self.sample_gt_diff = (
            "diff --git a/pkg/cli/models.go b/pkg/cli/models.go\n"
            "--- a/pkg/cli/models.go\n"
            "+++ b/pkg/cli/models.go\n"
            "@@ -1,0 +1,8 @@\n"
            "+// ListConfiguredModels lists configured models without network probes.\n"
            "+func ListConfiguredModels(cfg Config) []Model {\n"
            "+    if cfg.SkipRemoteProbe && cfg.MaxIdle > 5 { return resolveDefaultEndpoint(cfg) }\n"
            "+    return nil\n"
            "+}\n"
            "+func resolveDefaultEndpoint(cfg Config) []Model { return nil }\n"
        )
        self.sample_test_diff = (
            "diff --git a/tests/fixtures/extra.json b/tests/fixtures/extra.json\n"
            "--- /dev/null\n"
            "+++ b/tests/fixtures/extra.json\n"
            "@@ -0,0 +1,1 @@\n"
            '+{"flag": "--fixture-flag", "phrase": "ignore fixture text"}\n'
            "diff --git a/pkg/cli/cli_test.go b/pkg/cli/cli_test.go\n"
            "--- a/pkg/cli/cli_test.go\n"
            "+++ b/pkg/cli/cli_test.go\n"
            "@@ -1,0 +1,6 @@\n"
            "+func TestModelsCLI(t *testing.T) {\n"
            '+    out := ListConfiguredModels(cfg)\n'
            '+    res := Run("--check=false")\n'
            '+    assert(strings.Contains(res, "configured (not probed)") && strings.Contains(res, "v1.5.0"))\n'
            "+}\n"
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_happy_path_empty_tmpdir_isolation_backup_and_meta_stamping(self) -> None:
        raw_prompt = "# feat(cli): list configured models\n\nMinimal subject.\n"
        tdir = _make_task_dir(
            self.tasks_dir,
            "TASK-001",
            prompt=raw_prompt,
            meta={
                "short_id": "TASK-001",
                "title": "List configured models",
                "prompt_quality": "needs_review",
                "prompt_gaps": ["missing_cli_flag: --check=false"],
                "prompt_source": "mined",
                "prompt_synthesizer": None,
            },
            test_diff=self.sample_test_diff,
            gt_diff=self.sample_gt_diff,
            rejected_prompt="stale previous rejection\n",
        )
        good_md = _valid_six_section_prompt()
        fake = _RecordingFakeAdapter(
            [
                {
                    "wall_clock_seconds": 1.2,
                    "timed_out": False,
                    "tool_exit_code": 0,
                    "stdout": json.dumps({"response": good_md}),
                    "stderr": "",
                    "transcript_path": None,
                }
            ]
        )

        cfg = RefineConfig(
            tool="antigravity",
            model="gemini-4-neon-medium",
            timeout_seconds=120,
            max_retries=1,
            env={"CUSTOM_FLAG": "1"},
        )
        with patch("swe_ai_bench.refiner.create_adapter", return_value=fake):
            summary = TaskPromptRefiner().refine_tasks(self.tasks_dir, cfg)

        self.assertEqual(summary.refined_count, 1)
        self.assertEqual(summary.failed_count, 0)
        self.assertEqual(summary.results[0].status, "refined")
        self.assertEqual(summary.results[0].attempts, 1)
        self.assertEqual(summary.results[0].prompt_quality, "ready")

        # Verify empty TemporaryDirectory isolation and cleanup
        self.assertEqual(len(fake.calls), 1)
        call = fake.calls[0]
        self.assertTrue(call["worktree_exists"])
        self.assertEqual(call["worktree_entries"], [])
        self.assertFalse(call["worktree_path"].exists())
        self.assertFalse(call["stream_progress"])
        self.assertFalse(call["concurrent_mode"])
        self.assertEqual(call["model"], "gemini-4-neon-medium")
        self.assertEqual(call["timeout_seconds"], 120)
        self.assertEqual(call["extra_env"], {"CUSTOM_FLAG": "1"})

        # Verify zero GT body / private helper / fixture leakage in synthesis prompt
        self.assertIn("ListConfiguredModels", call["prompt"])
        self.assertIn("--check=false", call["prompt"])
        self.assertIn("configured (not probed)", call["prompt"])
        self.assertIn("pkg/cli", call["prompt"])
        self.assertNotIn("resolveDefaultEndpoint", call["prompt"])
        self.assertNotIn("SkipRemoteProbe", call["prompt"])
        self.assertNotIn("--fixture-flag", call["prompt"])

        # Verify atomic backup, prompt replacement, stale rejected cleanup, and meta stamping
        self.assertEqual((tdir / "prompt.raw.md").read_text(encoding="utf-8"), raw_prompt)
        self.assertEqual((tdir / "prompt.md").read_text(encoding="utf-8"), good_md)
        self.assertFalse((tdir / "prompt.rejected.md").exists())
        meta_after = json.loads((tdir / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta_after["short_id"], "TASK-001")
        self.assertEqual(meta_after["prompt_quality"], "ready")
        self.assertEqual(meta_after["prompt_gaps"], [])
        self.assertEqual(meta_after["prompt_source"], "synthesized")
        self.assertEqual(meta_after["prompt_synthesizer"], "antigravity:gemini-4-neon-medium")

    def test_anti_leakage_rejection_retries_with_sanitized_feedback_and_succeeds(self) -> None:
        tdir = _make_task_dir(
            self.tasks_dir,
            "TASK-001",
            prompt="# Raw\n",
            meta={"prompt_quality": "needs_review", "prompt_gaps": [], "prompt_source": "mined"},
            test_diff=self.sample_test_diff,
            gt_diff=self.sample_gt_diff,
        )
        leaky_draft = _valid_six_section_prompt(
            include_flag=False,
            extra_body="- See cli_test.go and call resolveDefaultEndpoint directly.",
        )
        clean_draft = _valid_six_section_prompt()
        fake = _RecordingFakeAdapter(
            [
                {
                    "wall_clock_seconds": 1.0,
                    "timed_out": False,
                    "tool_exit_code": 0,
                    "stdout": json.dumps({"result": leaky_draft}),
                    "stderr": "",
                    "transcript_path": None,
                },
                {
                    "wall_clock_seconds": 1.0,
                    "timed_out": False,
                    "tool_exit_code": 0,
                    "stdout": json.dumps({"result": clean_draft}),
                    "stderr": "",
                    "transcript_path": None,
                },
            ]
        )

        cfg = RefineConfig(tool="claude-code", model="claude-sonnet-5-5", max_retries=1)
        with patch("swe_ai_bench.refiner.create_adapter", return_value=fake):
            summary = TaskPromptRefiner().refine_tasks(self.tasks_dir, cfg)

        self.assertEqual(summary.refined_count, 1)
        self.assertEqual(summary.results[0].attempts, 2)
        self.assertFalse((tdir / "prompt.rejected.md").exists())
        self.assertEqual((tdir / "prompt.md").read_text(encoding="utf-8"), clean_draft)

        # Retry received fresh distinct temp dir and sanitized feedback (zero GT private symbols)
        self.assertEqual(len(fake.calls), 2)
        self.assertNotEqual(fake.calls[0]["worktree_path"], fake.calls[1]["worktree_path"])
        retry_prompt = fake.calls[1]["prompt"]
        self.assertIn("## Previous Draft Validation Feedback", retry_prompt)
        self.assertIn("leakage:test_file", retry_prompt)
        self.assertIn("leakage:private_symbol", retry_prompt)
        self.assertIn("coverage:missing_cli_flag: --check=false", retry_prompt)
        self.assertNotIn("resolveDefaultEndpoint", retry_prompt)

    def test_fail_closed_on_timeout_and_nonzero_exit_ignoring_partial_stdout(self) -> None:
        orig_prompt = "# Keep original untouched\n"
        tdir = _make_task_dir(
            self.tasks_dir,
            "TASK-001",
            prompt=orig_prompt,
            meta={"prompt_quality": "needs_review", "prompt_source": "mined"},
            test_diff=self.sample_test_diff,
            gt_diff=self.sample_gt_diff,
        )
        valid_stdout = json.dumps({"result": _valid_six_section_prompt()})
        fake = _RecordingFakeAdapter(
            [
                {
                    "wall_clock_seconds": 10.0,
                    "timed_out": True,
                    "tool_exit_code": -1,
                    "stdout": valid_stdout,
                    "stderr": "",
                    "transcript_path": None,
                },
                {
                    "wall_clock_seconds": 0.2,
                    "timed_out": False,
                    "tool_exit_code": 127,
                    "stdout": valid_stdout,
                    "stderr": "CLI executable not found",
                    "transcript_path": None,
                },
            ]
        )

        cfg = RefineConfig(tool="antigravity", model="m", max_retries=1)
        with patch("swe_ai_bench.refiner.create_adapter", return_value=fake):
            summary = TaskPromptRefiner().refine_tasks(self.tasks_dir, cfg)

        self.assertEqual(summary.failed_count, 1)
        self.assertEqual(summary.refined_count, 0)
        self.assertEqual(summary.results[0].attempts, 2)
        self.assertIn("127", summary.results[0].error or "")
        self.assertEqual((tdir / "prompt.md").read_text(encoding="utf-8"), orig_prompt)
        self.assertFalse((tdir / "prompt.raw.md").exists())
        rejected_txt = (tdir / "prompt.rejected.md").read_text(encoding="utf-8")
        self.assertIn("127", rejected_txt)

    def test_failed_refinement_preserves_ready_meta_and_marks_legacy_meta_needs_review(self) -> None:
        ready_meta_text = json.dumps(
            {
                "short_id": "TASK-001",
                "prompt_quality": "ready",
                "prompt_gaps": [],
                "prompt_source": "mined",
                "prompt_synthesizer": None,
            },
            indent=2,
        ) + "\n"
        t_ready = _make_task_dir(
            self.tasks_dir,
            "TASK-001",
            prompt="# Ready prompt\n",
            meta=ready_meta_text,
        )
        t_legacy = _make_task_dir(
            self.tasks_dir,
            "TASK-002",
            prompt="# Legacy prompt\n",
            meta={"short_id": "TASK-002", "title": "Legacy task"},
        )
        fake = _RecordingFakeAdapter(
            [
                {
                    "wall_clock_seconds": 0.1,
                    "timed_out": False,
                    "tool_exit_code": 0,
                    "stdout": "too short garbage",
                    "stderr": "",
                    "transcript_path": None,
                },
                {
                    "wall_clock_seconds": 0.1,
                    "timed_out": False,
                    "tool_exit_code": 0,
                    "stdout": "still short garbage",
                    "stderr": "",
                    "transcript_path": None,
                },
            ]
        )

        cfg = RefineConfig(tool="antigravity", model="m", max_retries=0)
        with patch("swe_ai_bench.refiner.create_adapter", return_value=fake):
            summary = TaskPromptRefiner().refine_tasks(self.tasks_dir, cfg)

        self.assertEqual(summary.failed_count, 2)
        # TASK-001 already ready -> meta.json preserved byte-for-byte unchanged
        self.assertEqual((t_ready / "meta.json").read_text(encoding="utf-8"), ready_meta_text)
        self.assertEqual(summary.results[0].prompt_quality, "ready")
        self.assertTrue((t_ready / "prompt.rejected.md").is_file())
        self.assertFalse((t_ready / "prompt.raw.md").exists())

        # TASK-002 legacy without prompt_quality -> marked needs_review without stamping synthesized
        legacy_after = json.loads((t_legacy / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(legacy_after["prompt_quality"], "needs_review")
        self.assertNotEqual(legacy_after.get("prompt_source"), "synthesized")
        self.assertEqual(summary.results[1].prompt_quality, "needs_review")
        self.assertTrue((t_legacy / "prompt.rejected.md").is_file())

    def test_rerefinement_preserves_prompt_raw_only_needs_review_and_dry_run(self) -> None:
        t1 = _make_task_dir(
            self.tasks_dir,
            "TASK-001",
            prompt="# Previous synthesized prompt\n",
            raw_prompt="# Original deterministic mined baseline\n",
            meta={"prompt_quality": "ready", "prompt_source": "synthesized"},
        )
        t2 = _make_task_dir(
            self.tasks_dir,
            "TASK-002",
            prompt="# Needs review baseline\n",
            meta={"prompt_quality": "needs_review", "prompt_source": "mined"},
        )

        # 1. --dry-run makes zero adapter calls and zero file writes
        dry_fake = _RecordingFakeAdapter([])
        with patch("swe_ai_bench.refiner.create_adapter", return_value=dry_fake):
            dry_summary = TaskPromptRefiner().refine_tasks(
                self.tasks_dir,
                RefineConfig(tool="antigravity", model="", dry_run=True),
            )
        self.assertEqual(len(dry_fake.calls), 0)
        self.assertEqual([r.status for r in dry_summary.results], ["dry_run", "dry_run"])
        self.assertEqual(dry_summary.attempted_count, 0)
        self.assertFalse((t2 / "prompt.raw.md").exists())

        # 2. --only-needs-review skips TASK-001 and refines TASK-002
        good_md = _valid_six_section_prompt()
        fake_nr = _RecordingFakeAdapter(
            [
                {
                    "wall_clock_seconds": 0.5,
                    "timed_out": False,
                    "tool_exit_code": 0,
                    "stdout": good_md,
                    "stderr": "",
                    "transcript_path": None,
                }
            ]
        )
        with patch("swe_ai_bench.refiner.create_adapter", return_value=fake_nr):
            nr_summary = TaskPromptRefiner().refine_tasks(
                self.tasks_dir,
                RefineConfig(tool="antigravity", model="m", only_needs_review=True),
            )
        self.assertEqual(nr_summary.skipped_count, 1)
        self.assertEqual(nr_summary.refined_count, 1)
        self.assertEqual(len(fake_nr.calls), 1)
        self.assertIn("Needs review baseline", fake_nr.calls[0]["prompt"])

        # 3. Explicit re-refinement of TASK-001 reads prompt.raw.md and NEVER overwrites prompt.raw.md
        new_good = _valid_six_section_prompt(extra_body="- Updated requirements pass two.")
        fake_re = _RecordingFakeAdapter(
            [
                {
                    "wall_clock_seconds": 0.5,
                    "timed_out": False,
                    "tool_exit_code": 0,
                    "stdout": new_good,
                    "stderr": "",
                    "transcript_path": None,
                }
            ]
        )
        with patch("swe_ai_bench.refiner.create_adapter", return_value=fake_re):
            re_summary = TaskPromptRefiner().refine_tasks(
                self.tasks_dir,
                RefineConfig(tool="antigravity", model="m2", task_ids=("TASK-001",)),
            )
        self.assertEqual(re_summary.refined_count, 1)
        self.assertIn("Original deterministic mined baseline", fake_re.calls[0]["prompt"])
        self.assertNotIn("Previous synthesized prompt", fake_re.calls[0]["prompt"])
        self.assertEqual(
            (t1 / "prompt.raw.md").read_text(encoding="utf-8"),
            "# Original deterministic mined baseline\n",
        )
        self.assertEqual((t1 / "prompt.md").read_text(encoding="utf-8"), new_good)

    def test_legacy_eval_patch_missing_and_corrupt_meta_handled_gracefully(self) -> None:
        # Corrupt JSON meta, non-object JSON meta, invalid UTF-8 bytes meta, and legacy bundle
        t_bad1 = _make_task_dir(self.tasks_dir, "TASK-001", prompt="# Bad1\n", meta="{invalid json")
        t_bad2 = _make_task_dir(self.tasks_dir, "TASK-002", prompt="# Bad2\n", meta="[1, 2, 3]")
        t_bad3 = _make_task_dir(self.tasks_dir, "TASK-003", prompt="# Bad3\n", meta=None)
        (t_bad3 / "meta.json").write_bytes(b"\xff\xfe\x00invalid")
        t_legacy = _make_task_dir(
            self.tasks_dir,
            "TASK-004",
            prompt="# Legacy manual task\n",
            meta=None,
            eval_diff=(
                "diff --git a/tests/test_legacy.py b/tests/test_legacy.py\n"
                "--- a/tests/test_legacy.py\n"
                "+++ b/tests/test_legacy.py\n"
                "@@ -1,0 +1,2 @@\n"
                '+assert run("--check=false") == "configured (not probed)"\n'
            ),
        )

        # Under --only-needs-review, missing meta.json is skipped ("unknown")
        with patch("swe_ai_bench.refiner.create_adapter", return_value=_RecordingFakeAdapter([])):
            skip_sum = TaskPromptRefiner().refine_tasks(
                self.tasks_dir,
                RefineConfig(tool="antigravity", model="m", only_needs_review=True, task_ids=("TASK-004",)),
            )
        self.assertEqual(skip_sum.skipped_count, 1)
        self.assertEqual(skip_sum.results[0].prompt_quality, "unknown")

        # Full batch handles corrupt/non-UTF-8 meta cleanly without aborting TASK-004
        good_md = _valid_six_section_prompt()
        fake = _RecordingFakeAdapter(
            [
                {
                    "wall_clock_seconds": 0.4,
                    "timed_out": False,
                    "tool_exit_code": 0,
                    "stdout": json.dumps({"response": good_md}),
                    "stderr": "",
                    "transcript_path": None,
                }
            ]
        )
        with patch("swe_ai_bench.refiner.create_adapter", return_value=fake):
            summary = TaskPromptRefiner().refine_tasks(
                self.tasks_dir,
                RefineConfig(tool="antigravity", model="m"),
            )

        self.assertEqual(summary.failed_count, 3)
        self.assertEqual(summary.refined_count, 1)
        self.assertIn("Invalid meta.json", summary.results[0].error or "")
        self.assertIn("Invalid meta.json", summary.results[1].error or "")
        self.assertIn("Invalid meta.json", summary.results[2].error or "")
        self.assertEqual((t_bad1 / "prompt.md").read_text(encoding="utf-8"), "# Bad1\n")
        self.assertEqual((t_bad2 / "prompt.md").read_text(encoding="utf-8"), "# Bad2\n")
        self.assertEqual((t_bad3 / "prompt.md").read_text(encoding="utf-8"), "# Bad3\n")

        # TASK-004 received eval_patch.diff contract requirements and created minimal 4-key meta.json
        self.assertIn("--check=false", fake.calls[0]["prompt"])
        self.assertIn("configured (not probed)", fake.calls[0]["prompt"])
        created_meta = json.loads((t_legacy / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(
            set(created_meta.keys()),
            {"prompt_quality", "prompt_gaps", "prompt_source", "prompt_synthesizer"},
        )
        self.assertEqual(created_meta["prompt_quality"], "ready")
        self.assertEqual(created_meta["prompt_source"], "synthesized")

    def test_real_subprocess_command_template_adapter_isolated_empty_cwd(self) -> None:
        tdir = _make_task_dir(
            self.tasks_dir,
            "TASK-001",
            prompt="# Subprocess task\n",
            meta={"prompt_quality": "needs_review", "prompt_source": "mined"},
            test_diff=self.sample_test_diff,
            gt_diff=self.sample_gt_diff,
        )
        good_md = _valid_six_section_prompt()
        helper_script = self.tmp_dir / "fake_cli.py"
        helper_script.write_text(
            "import json, os, sys\n"
            "cwd_items = os.listdir(os.getcwd())\n"
            "assert cwd_items == [], f'expected empty cwd, got {cwd_items}'\n"
            "assert not os.path.exists('.git')\n"
            "prompt = os.environ['BENCHMARK_PROMPT']\n"
            "assert 'ListConfiguredModels' in prompt\n"
            "assert 'resolveDefaultEndpoint' not in prompt\n"
            f"print(json.dumps({{'result': {good_md!r}}}))\n",
            encoding="utf-8",
        )
        cfg = RefineConfig(
            tool="custom",
            model="local-test",
            argv=(sys.executable, str(helper_script)),
            timeout_seconds=30,
            max_retries=0,
        )
        summary = TaskPromptRefiner().refine_tasks(self.tasks_dir, cfg)
        self.assertEqual(summary.refined_count, 1)
        self.assertEqual((tdir / "prompt.md").read_text(encoding="utf-8"), good_md)
        self.assertEqual((tdir / "prompt.raw.md").read_text(encoding="utf-8"), "# Subprocess task\n")

    def test_a1_refiner_defaults_and_gt_backed_literal_filtering(self) -> None:
        from swe_ai_bench.refiner import DEFAULT_REFINE_MODEL, DEFAULT_REFINE_TOOL

        self.assertEqual(DEFAULT_REFINE_TOOL, "antigravity")
        self.assertEqual(DEFAULT_REFINE_MODEL, "gemini-4-neon-high")
        default_cfg = RefineConfig()
        self.assertEqual(default_cfg.tool, "antigravity")
        self.assertEqual(default_cfg.model, "gemini-4-neon-high")

        # 1. With non-empty ground_truth.diff: test-only fixtures are excluded from required_literals
        gt_diff = (
            "diff --git a/pkg/status.go b/pkg/status.go\n"
            "--- a/pkg/status.go\n"
            "+++ b/pkg/status.go\n"
            "@@ -1,1 +1,4 @@\n"
            " package pkg\n"
            '+func RenderStatus() string {\n'
            '+    return "configured (not probed)"\n'
            "+}\n"
        )
        test_diff = (
            "diff --git a/pkg/status_test.go b/pkg/status_test.go\n"
            "--- a/pkg/status_test.go\n"
            "+++ b/pkg/status_test.go\n"
            "@@ -0,0 +1,5 @@\n"
            "+func TestRenderStatus(t *testing.T) {\n"
            '+    assert.Equal(t, "configured (not probed)", RenderStatus())\n'
            '+    assert.Equal(t, "v0.3.0", sampleFixtureVersion)\n'
            '+    assert.Contains(t, q, "Explain issues for pods/sample/app-1")\n'
            "+}\n"
        )
        _make_task_dir(
            self.tasks_dir,
            "TASK-A1-GT",
            prompt="# Task: status label\n",
            meta={"prompt_quality": "needs_review", "prompt_source": "mined"},
            test_diff=test_diff,
            gt_diff=gt_diff,
        )
        # Clean prompt includes RenderStatus and "configured (not probed)" ONLY (omits fixture v0.3.0 & pod query)
        clean_md = (
            "# Format Offline Status Label\n\n"
            "## Problem Context\n"
            "Render a clear offline status string without probing remote endpoints.\n\n"
            "## Requirements\n"
            "- Return `configured (not probed)` when status is rendered offline.\n\n"
            "## Public API & CLI Contracts\n"
            "- Export `RenderStatus() string` returning `configured (not probed)`.\n\n"
            "## Edge Cases\n"
            "- Handle offline mode deterministically with zero external calls.\n\n"
            "## Acceptance Criteria\n"
            "- `RenderStatus()` returns the exact string `configured (not probed)`.\n\n"
            "## Target Scope\n"
            "- Production source code under `pkg/` implementing offline status rendering.\n"
        )
        fake = _RecordingFakeAdapter(
            [
                {
                    "wall_clock_seconds": 0.2,
                    "timed_out": False,
                    "tool_exit_code": 0,
                    "stdout": json.dumps({"response": clean_md}),
                    "stderr": "",
                    "transcript_path": None,
                }
            ]
        )
        with patch("swe_ai_bench.refiner.create_adapter", return_value=fake):
            res_gt = TaskPromptRefiner().refine_tasks(
                self.tasks_dir,
                RefineConfig(task_ids=("TASK-A1-GT",), max_retries=0),
            )
        self.assertEqual(res_gt.refined_count, 1)
        self.assertEqual(res_gt.failed_count, 0)
        self.assertEqual(fake.calls[0]["model"], "gemini-4-neon-high")

        # 2. With empty ground_truth.diff: fallback requires test assertion literals (missing v0.3.0 fails coverage)
        _make_task_dir(
            self.tasks_dir,
            "TASK-A1-NOGT",
            prompt="# Task: status label\n",
            meta={"prompt_quality": "needs_review", "prompt_source": "mined"},
            test_diff=test_diff,
            gt_diff="",
        )
        fake_no_gt = _RecordingFakeAdapter(
            [
                {
                    "wall_clock_seconds": 0.2,
                    "timed_out": False,
                    "tool_exit_code": 0,
                    "stdout": json.dumps({"response": clean_md}),
                    "stderr": "",
                    "transcript_path": None,
                }
            ]
        )
        with patch("swe_ai_bench.refiner.create_adapter", return_value=fake_no_gt):
            res_nogt = TaskPromptRefiner().refine_tasks(
                self.tasks_dir,
                RefineConfig(task_ids=("TASK-A1-NOGT",), max_retries=0),
            )
        self.assertEqual(res_nogt.failed_count, 1)
        self.assertTrue(any("v0.3.0" in v for v in res_nogt.results[0].violations))


if __name__ == "__main__":
    unittest.main()
