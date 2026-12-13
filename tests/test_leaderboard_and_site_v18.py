from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parent.parent

LEGACY_TOKENS = (
    "." + "gemini/",
    "GEMINI" + ".md",
    "CODEX" + ".md",
    "." + "cursorrules",
    "copilot" + "-instructions",
    "." + "claude/commands",
    "Gemini " + "CLI",
)
HOME_PATH_RE = re.compile(r"/(Users|home)/[A-Za-z0-9_][A-Za-z0-9._-]*")
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
SENSITIVE_SECRET_RE = re.compile(
    r"(AIza[0-9A-Za-z_-]{20,}|sk-ant-[0-9A-Za-z_-]+|@(developer|cloudbuild)\.gserviceaccount\.com)"
)


class TestLeaderboardSuitesAndConfigV18(unittest.TestCase):
    def test_suites_manifest_and_pinned_python_go_tasks(self) -> None:
        from swe_ai_bench.miner import TaskLoader

        manifest_path = REPO_ROOT / "benchmarks" / "suites.json"
        self.assertTrue(manifest_path.is_file(), "Missing benchmarks/suites.json")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest.get("schema_version"), "1")

        suites = manifest.get("suites")
        self.assertIsInstance(suites, list)
        self.assertEqual(len(suites), 2)

        by_lang = {s["language"]: s for s in suites}
        self.assertEqual(set(by_lang.keys()), {"python", "go"})
        self.assertEqual(by_lang["python"]["suite_id"], "python-swe-ai-bench")
        self.assertEqual(by_lang["python"]["repo_url"], "https://github.com/cc4i/swe-ai-bench.git")
        self.assertEqual(by_lang["python"]["tasks_dir"], "suites/python")
        self.assertEqual(by_lang["go"]["suite_id"], "go-kais")
        self.assertEqual(by_lang["go"]["repo_url"], "https://github.com/cc4i/kais.git")
        self.assertEqual(by_lang["go"]["tasks_dir"], "suites/go")

        for lang in ("python", "go"):
            suite_dir = REPO_ROOT / "benchmarks" / by_lang[lang]["tasks_dir"]
            self.assertTrue(suite_dir.is_dir(), f"Missing suite directory {suite_dir}")
            tasks = TaskLoader.load_tasks(suite_dir)
            self.assertEqual(len(tasks), 4, f"Expected 4 pinned tasks for {lang}, got {len(tasks)}")

            difficulties: set[str] = set()
            for task in tasks:
                task_dir = suite_dir / task.task_id
                self.assertRegex(task.base_commit, HEX40_RE, f"Invalid base_commit in {task.task_id}")
                self.assertTrue(task_dir.is_dir())
                meta = json.loads((task_dir / "meta.json").read_text(encoding="utf-8"))
                self.assertIs(meta.get("verified"), True, f"Task {task.task_id} must have verified: true")
                self.assertEqual(meta.get("prompt_quality"), "ready", f"Task {task.task_id} must have prompt_quality: ready")
                difficulties.add(str(meta.get("difficulty", "")))
                self.assertTrue((task_dir / "test_cmd.txt").is_file(), f"Missing test_cmd.txt in {task.task_id}")

                for file_path in sorted(task_dir.rglob("*")):
                    if not file_path.is_file():
                        continue
                    content = file_path.read_text(encoding="utf-8", errors="replace")
                    for tok in LEGACY_TOKENS:
                        self.assertNotIn(tok, content, f"Legacy token {tok!r} in {file_path}")
                    self.assertIsNone(HOME_PATH_RE.search(content), f"Home path leak in {file_path}")
                    self.assertIsNone(SENSITIVE_SECRET_RE.search(content), f"Sensitive credential/SA in {file_path}")

            self.assertGreaterEqual(len(difficulties), 2, f"Expected balanced difficulties for {lang}")

    def test_litellm_models_yaml_vertex_adc_no_static_keys(self) -> None:
        cfg_path = REPO_ROOT / "benchmarks" / "litellm-models.yaml"
        self.assertTrue(cfg_path.is_file(), "Missing benchmarks/litellm-models.yaml")
        text = cfg_path.read_text(encoding="utf-8")

        self.assertIn("drop_params: true", text)
        self.assertIn("modify_params: true", text)
        self.assertIn("set_verbose: false", text)
        self.assertIn("general_settings:", text)
        self.assertIn("disable_spend_logs: true", text)
        for alias, upstream, effort in (
            ("gemini-4-neon-medium", "vertex_ai/gemini-4-neon", "medium"),
            ("gemini-4-neon-high", "vertex_ai/gemini-4-neon", "high"),
            ("claude-opus-5-5-high", "vertex_ai/claude-opus-5-5", "high"),
            ("opus-5.5-high", "vertex_ai/claude-opus-5-5", "high"),
        ):
            self.assertIn(f"model_name: {alias}", text)
            self.assertIn(f"model: {upstream}", text)
            self.assertIn(f"reasoning_effort: {effort}", text)

        self.assertIn("os.environ/VERTEXAI_PROJECT", text)
        self.assertIn("os.environ/VERTEXAI_LOCATION", text)
        self.assertIsNone(SENSITIVE_SECRET_RE.search(text))

    def test_leaderboard_matrix_uses_native_adapters_across_six_configs(self) -> None:
        from swe_ai_bench.adapters import AntigravityAdapter, ClaudeCodeAdapter, create_adapter
        from swe_ai_bench.cli import _load_matrix_file

        matrix_path = REPO_ROOT / "benchmarks" / "leaderboard-matrix.json"
        self.assertTrue(matrix_path.is_file(), "Missing benchmarks/leaderboard-matrix.json")
        entries = _load_matrix_file(matrix_path)
        self.assertEqual(len(entries), 6)

        expected = {
            "agy:gemini-4-neon-medium": ("antigravity", "gemini-4-neon-medium", "gemini-4-neon", AntigravityAdapter),
            "agy:gemini-4-neon-high": ("antigravity", "gemini-4-neon-high", "gemini-4-neon", AntigravityAdapter),
            "agy:opus-5.5-high": ("antigravity", "claude-opus-5-5-high", "claude-opus-5-5", AntigravityAdapter),
            "claude:gemini-4-neon-medium": ("claude-code", "gemini-4-neon-medium", "gemini-4-neon", ClaudeCodeAdapter),
            "claude:gemini-4-neon-high": ("claude-code", "gemini-4-neon-high", "gemini-4-neon", ClaudeCodeAdapter),
            "claude:opus-5.5-high": ("claude-code", "claude-opus-5-5-high", "claude-opus-5-5", ClaudeCodeAdapter),
        }
        seen: set[str] = set()
        for entry in entries:
            self.assertIn(entry.config_id, expected)
            seen.add(entry.config_id)
            tool, model, canonical, adapter_cls = expected[entry.config_id]
            self.assertEqual(entry.tool, tool)
            self.assertEqual(entry.model, model)
            self.assertEqual(entry.canonical_model, canonical)
            self.assertIsNone(entry.argv, f"Native adapter entry {entry.config_id} must omit argv")
            self.assertIsNone(entry.command_template, f"Native adapter entry {entry.config_id} must omit command_template")
            expected_env = {
                "claude:gemini-4-neon-medium": {"CLAUDE_CODE_EFFORT_LEVEL": "medium"},
                "claude:gemini-4-neon-high": {"CLAUDE_CODE_EFFORT_LEVEL": "high"},
                "claude:opus-5.5-high": {"CLAUDE_CODE_EFFORT_LEVEL": "high"},
            }.get(entry.config_id, {})
            self.assertEqual(entry.env, expected_env, f"Unexpected env on {entry.config_id}")
            adapter = create_adapter(entry)
            self.assertIsInstance(adapter, adapter_cls)
        self.assertEqual(seen, set(expected.keys()))

    def test_dockerfile_claude_installs_google_auth_in_litellm_venv(self) -> None:
        df_text = (REPO_ROOT / "docker" / "Dockerfile.claude").read_text(encoding="utf-8")
        self.assertIn("litellm[proxy]", df_text)
        self.assertIn("google-auth", df_text)
        self.assertIn("/opt/litellm-venv", df_text)

    def test_cloud_leaderboard_dry_run_packages_real_suites_into_12_shards(self) -> None:
        from swe_ai_bench import cloud
        from swe_ai_bench.cli import _load_matrix_file
        from swe_ai_bench.miner import TaskLoader

        py_tasks = TaskLoader.load_tasks(REPO_ROOT / "benchmarks" / "suites" / "python")
        go_tasks = TaskLoader.load_tasks(REPO_ROOT / "benchmarks" / "suites" / "go")
        all_shas = sorted({t.base_commit for t in [*py_tasks, *go_tasks]})

        entries = _load_matrix_file(REPO_ROOT / "benchmarks" / "leaderboard-matrix.json")

        bundle_calls: list[tuple[str, list[str]]] = []

        def fake_subproc_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["git", "clone"]:
                Path(cmd[-1]).mkdir(parents=True, exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        def fake_bundle(repo_path: Path, tasks: list, bundle_path: Path) -> None:
            bundle_calls.append((repo_path.name, [t.base_commit for t in tasks]))
            bundle_path.write_bytes(b"# v2 git bundle\n")

        with (
            patch(
                "swe_ai_bench.cloud.resolve_image_digest",
                side_effect=lambda img: f"{img.rsplit(':', 1)[0]}@sha256:" + "a" * 64,
            ),
            patch("swe_ai_bench.cloud.subprocess.run", side_effect=fake_subproc_run),
            patch("swe_ai_bench.cloud.build_truncated_git_bundle", side_effect=fake_bundle),
            patch("sys.stdout") as mock_out,
        ):
            rc = cloud.cloud_leaderboard_run(
                suite_manifest=REPO_ROOT / "benchmarks" / "suites.json",
                matrix=entries,
                cloud_project="demo-project",
                cloud_bucket="demo-bucket",
                cloud_finalize_dispatch="cc4i/swe-ai-bench",
                litellm_config=REPO_ROOT / "benchmarks" / "litellm-models.yaml",
                cloud_dry_run=True,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(len(bundle_calls), 2)
        mined_shas = sorted(sha for _, shas in bundle_calls for sha in shas)
        self.assertEqual(mined_shas, all_shas)
        written = "".join(c.args[0] for c in mock_out.write.call_args_list if c.args)
        self.assertIn("suites=2 shards=12", written)


def _sample_snapshot(
    *,
    sweep_id: str,
    created_at: str,
    model: str = "gemini-4-neon-high",
    config_id: str = "agy:gemini-4-neon-high",
    harness: str = "agy",
    harness_transport: str = "native",
    harness_image: str = "us-central1-docker.pkg.dev/private-proj/swe-ai-bench/harness-agy@sha256:" + "a" * 64,
    languages: tuple[str, ...] = ("python", "go"),
    cprt_usd: float | None = 0.42,
    swe_ai_bench_version: str = "1.8.0",
) -> dict:
    return {
        "schema_version": "1",
        "sweep_id": sweep_id,
        "created_at": created_at,
        "trigger_reason": "cli_upgrade",
        "swe_ai_bench_version": swe_ai_bench_version,
        "harness_versions": {harness: "0.9.4"},
        "suites": [
            {
                "language": lang,
                "repo_slug": "cc4i/swe-ai-bench" if lang == "python" else "cc4i/kais",
                "task_count": 4,
                "suite_hash": "b" * 64,
            }
            for lang in languages
        ],
        "entries": [
            {
                "language": lang,
                "harness": harness,
                "harness_transport": harness_transport,
                "model": model,
                "config_id": config_id,
                "harness_version": "0.9.4",
                "harness_image": harness_image,
                "tasks_passed": 3 if cprt_usd is not None else 0,
                "tasks_total": 4,
                "pass_at_1": 75.0 if cprt_usd is not None else 0.0,
                "avg_cost_usd": 0.31,
                "cprt_usd": cprt_usd,
                "avg_turns": 12.5,
                "median_latency_s": 84.0,
                "failure_counts": {"passed": 3, "test_failed": 1} if cprt_usd is not None else {"test_failed": 4},
            }
            for lang in languages
        ],
    }


class TestStaticSiteGeneratorV18(unittest.TestCase):
    def test_build_site_validation_and_symlink_rejection(self) -> None:
        from swe_ai_bench.site import SiteBuildError, build_site

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snap_dir = root / "snapshots"
            out_dir = root / "_site"

            # Missing snapshots_dir
            with self.assertRaises(SiteBuildError):
                build_site(snapshots_dir=snap_dir, output_dir=out_dir)

            snap_dir.mkdir()
            # Empty snapshots_dir (only hidden dotfile and non-.json file)
            (snap_dir / ".hidden.json").write_text(json.dumps(_sample_snapshot(sweep_id="sweep_hidden01", created_at="2026-12-13T01:00:00Z")), encoding="utf-8")
            (snap_dir / "README.txt").write_text("ignore", encoding="utf-8")
            with self.assertRaises(SiteBuildError):
                build_site(snapshots_dir=snap_dir, output_dir=out_dir)

            # Malformed JSON
            bad_file = snap_dir / "bad.json"
            bad_file.write_text("{not-json", encoding="utf-8")
            with self.assertRaises(SiteBuildError):
                build_site(snapshots_dir=snap_dir, output_dir=out_dir)
            bad_file.unlink()

            # Symlinked snapshot file
            real_json = root / "real.json"
            real_json.write_text(json.dumps(_sample_snapshot(sweep_id="sweep_20261213_01", created_at="2026-12-13T01:00:00Z")), encoding="utf-8")
            link_json = snap_dir / "sweep_20261213_01.json"
            link_json.symlink_to(real_json)
            with self.assertRaises(SiteBuildError):
                build_site(snapshots_dir=snap_dir, output_dir=out_dir)
            link_json.unlink()

            # Symlinked snapshots_dir
            link_dir = root / "link_snaps"
            link_dir.symlink_to(snap_dir)
            with self.assertRaises(SiteBuildError):
                build_site(snapshots_dir=link_dir, output_dir=out_dir)

            # Duplicate sweep_id across files
            (snap_dir / "a.json").write_text(json.dumps(_sample_snapshot(sweep_id="sweep_20261213_dup", created_at="2026-12-13T01:00:00Z")), encoding="utf-8")
            (snap_dir / "b.json").write_text(json.dumps(_sample_snapshot(sweep_id="sweep_20261213_dup", created_at="2026-12-13T02:00:00Z")), encoding="utf-8")
            with self.assertRaises(SiteBuildError):
                build_site(snapshots_dir=snap_dir, output_dir=out_dir)

    def test_build_site_scrubs_images_escapes_bootstrap_and_enforces_csp(self) -> None:
        from swe_ai_bench.site import build_site

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snap_dir = root / "snapshots"
            snap_dir.mkdir()
            out_dir = root / "_site"

            xss_snap = _sample_snapshot(
                sweep_id="sweep_20261213_xss",
                created_at="2026-12-13T02:00:00Z",
                model="evil</script><script>alert(1)</script>\u2028",
                config_id="agy:evil</script>",
                harness_image="us-central1-docker.pkg.dev/secret-project-123/swe-ai-bench/harness-agy@sha256:" + "c" * 64,
                languages=("python",),
                cprt_usd=None,
            )
            (snap_dir / "sweep_20261213_xss.json").write_text(json.dumps(xss_snap), encoding="utf-8")

            res = build_site(snapshots_dir=snap_dir, output_dir=out_dir, title="Custom Bench")
            self.assertEqual(res.snapshot_count, 1)
            self.assertEqual(res.latest_sweep_id, "sweep_20261213_xss")

            index_html = (out_dir / "index.html").read_text(encoding="utf-8")
            self.assertIn("Custom Bench", index_html)
            self.assertIn(
                "default-src 'none'; style-src 'self'; script-src 'self'; img-src 'self' data:; connect-src 'self';",
                index_html,
            )
            self.assertNotIn("unsafe-inline", index_html)
            self.assertNotIn("https://cdn", index_html)
            self.assertIn('<dialog id="detail-dialog"', index_html)
            self.assertIn('closedby="any"', index_html)

            site_css = (out_dir / "assets" / "site.css").read_text(encoding="utf-8")
            for token in (
                "color-scheme: light dark",
                "prefers-color-scheme: dark",
                "light-dark(",
                "prefers-reduced-motion",
                "--series-0",
                "--series-5",
                ".leader-line",
                ".series-dimmed",
            ):
                self.assertIn(token, site_css)

            site_js = (out_dir / "assets" / "site.js").read_text(encoding="utf-8")
            for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
                self.assertNotIn(forbidden, site_js)
            self.assertIn("window.__SWE_AI_BENCH_BOOTSTRAP__", site_js)
            self.assertIn("target === dlg", site_js)
            for helper_tok in (
                "seriesColor",
                "drawMarker",
                "buildLegendSwatch",
                "resolveVerticalLabels",
                "scatter-legend",
                "trend-legend",
                "leader-line",
            ):
                self.assertIn(helper_tok, site_js)

            bootstrap_js = (out_dir / "data" / "bootstrap.js").read_text(encoding="utf-8")
            self.assertNotIn("</script>", bootstrap_js)
            self.assertIn("\\u003c/script\\u003e", bootstrap_js)
            self.assertIn("\\u2028", bootstrap_js)
            self.assertNotIn("secret-project-123", bootstrap_js)

            emitted_index = json.loads((out_dir / "data" / "index.json").read_text(encoding="utf-8"))
            self.assertEqual(emitted_index["latest_sweep_id"], "sweep_20261213_xss")
            emitted_snap = json.loads((out_dir / "data" / "snapshots" / "sweep_20261213_xss.json").read_text(encoding="utf-8"))
            self.assertEqual(emitted_snap["entries"][0]["harness_image"], "harness-agy@sha256:" + "c" * 64)
            self.assertIsNone(emitted_snap["entries"][0]["cprt_usd"])

            node_bin = shutil.which("node")
            if node_bin is not None:
                for js_rel in ("assets/site.js", "data/bootstrap.js"):
                    js_chk = subprocess.run([node_bin, "--check", str(out_dir / js_rel)], capture_output=True, text=True, check=False)
                    self.assertEqual(js_chk.returncode, 0, f"node --check failed on {js_rel}: {js_chk.stderr}")

    def test_build_site_multi_snapshot_ordering_and_cli_exit_codes(self) -> None:
        from swe_ai_bench.cli import main as cli_main

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snap_dir = root / "snapshots"
            snap_dir.mkdir()
            out_dir = root / "_site"

            # Empty error exit code 2
            empty_dir = root / "empty"
            empty_dir.mkdir()
            rc_err = cli_main(["site", "build", "--snapshots-dir", str(empty_dir), "--output-dir", str(out_dir)])
            self.assertEqual(rc_err, 2)

            (snap_dir / "older.json").write_text(
                json.dumps(_sample_snapshot(sweep_id="sweep_20261212_01", created_at="2026-12-12T10:00:00Z", swe_ai_bench_version="1.7.0")),
                encoding="utf-8",
            )
            (snap_dir / "newer.json").write_text(
                json.dumps(_sample_snapshot(sweep_id="sweep_20261213_02", created_at="2026-12-13T10:00:00Z", swe_ai_bench_version="1.8.0")),
                encoding="utf-8",
            )
            rc_ok = cli_main(["site", "build", "--snapshots-dir", str(snap_dir), "--output-dir", str(out_dir)])
            self.assertEqual(rc_ok, 0)

            index_data = json.loads((out_dir / "data" / "index.json").read_text(encoding="utf-8"))
            self.assertEqual(index_data["latest_sweep_id"], "sweep_20261213_02")
            self.assertEqual([s["sweep_id"] for s in index_data["snapshots"]], ["sweep_20261213_02", "sweep_20261212_01"])
            self.assertEqual([s["sweep_id"] for s in index_data["timeline"]], ["sweep_20261212_01", "sweep_20261213_02"])


class TestLeaderboardAndPagesWorkflowsV18(unittest.TestCase):
    def test_workflows_yaml_syntax_and_zero_vars_secrets_exposure(self) -> None:
        wf_names = ("leaderboard-bench.yml", "prebake-images.yml", "pages.yml")
        wf_paths = [REPO_ROOT / ".github" / "workflows" / name for name in wf_names]
        for wf_path in wf_paths:
            self.assertTrue(wf_path.is_file(), f"Missing workflow {wf_path}")
            text = wf_path.read_text(encoding="utf-8")
            self.assertNotIn("vars.GCP_", text, f"Plaintext vars.GCP_ forbidden in {wf_path.name}")
            self.assertIsNone(
                re.search(r"^\s*if:\s*.*secrets\.", text, flags=re.MULTILINE),
                f"Job/step-level if referencing secrets.* directly is forbidden in {wf_path.name}",
            )
            self.assertIn("check-gcp", text, f"Missing step-level check-gcp gate in {wf_path.name}")
            self.assertIsNone(SENSITIVE_SECRET_RE.search(text), f"Sensitive credential/SA in {wf_path.name}")

        proc = subprocess.run(
            ["ruby", "-ryaml", "-e", "ARGV.each { |f| YAML.load_file(f) }", *[str(p) for p in wf_paths]],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"YAML parse error: {proc.stderr}")

    def test_prebake_triggers_leaderboard_on_claude_agy_or_release(self) -> None:
        prebake_text = (REPO_ROOT / ".github" / "workflows" / "prebake-images.yml").read_text(encoding="utf-8")
        self.assertIn("trigger-leaderboard:", prebake_text)
        self.assertIn("needs: prebake", prebake_text)
        self.assertIn("uses: ./.github/workflows/leaderboard-bench.yml", prebake_text)
        self.assertIn("secrets: inherit", prebake_text)
        self.assertIn("claude_changed == 'true'", prebake_text)
        self.assertIn("agy_changed == 'true'", prebake_text)
        self.assertIn("release_promoted == 'true'", prebake_text)
        self.assertIn("id-token: write", prebake_text)

    def test_leaderboard_bench_workflow_contracts(self) -> None:
        lb_text = (REPO_ROOT / ".github" / "workflows" / "leaderboard-bench.yml").read_text(encoding="utf-8")
        for required in (
            "workflow_call:",
            "workflow_dispatch:",
            "benchmarks/leaderboard-matrix.json",
            "benchmarks/litellm-models.yaml",
            "GCP_WIF_PROVIDER",
            "GCP_SERVICE_ACCOUNT",
            "GCP_PROJECT_ID",
            "GCP_BUCKET",
            "GCP_ARTIFACT_REGISTRY",
            "PYTHONPATH=src python3 -m swe_ai_bench cloud leaderboard-run",
            "--suite-manifest benchmarks/suites.json",
            "--matrix benchmarks/leaderboard-matrix.json",
            "--litellm-config benchmarks/litellm-models.yaml",
            "--cloud-finalize-dispatch",
        ):
            self.assertIn(required, lb_text)
        self.assertNotIn("--cloud-no-wait", lb_text)

    def test_pages_workflow_contracts(self) -> None:
        pages_text = (REPO_ROOT / ".github" / "workflows" / "pages.yml").read_text(encoding="utf-8")
        for required in (
            "repository_dispatch:",
            "leaderboard-ready",
            "workflow_dispatch:",
            "pages: write",
            "id-token: write",
            "^[a-z0-9_-]{8,64}$",
            "GCP_WIF_PROVIDER",
            "GCP_SERVICE_ACCOUNT",
            "GCP_PROJECT_ID",
            "GCP_BUCKET",
            "PYTHONPATH=src python3 -m swe_ai_bench site build",
            "actions/upload-pages-artifact@v3",
            "actions/deploy-pages@v4",
        ):
            self.assertIn(required, pages_text)


if __name__ == "__main__":
    unittest.main()
