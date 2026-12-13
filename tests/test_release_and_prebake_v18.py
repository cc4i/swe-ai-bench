from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch
import urllib.error


REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"


def _load_script_module(name: str, path: Path):
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class TestReleaseAndPrebakeV18(unittest.TestCase):
    def test_version_and_release_please_config_sync(self) -> None:
        from swe_ai_bench import __version__

        pyproject_data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        project = pyproject_data["project"]
        pkg_version = project["version"]
        self.assertRegex(pkg_version, r"^\d+\.\d+\.\d+$")
        self.assertEqual(__version__, pkg_version)
        self.assertEqual(project["dependencies"], [])
        self.assertEqual(project["requires-python"], ">=3.14")

        manifest = json.loads((REPO_ROOT / ".release-please-manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest, {".": pkg_version})

        rp_cfg = json.loads((REPO_ROOT / "release-please-config.json").read_text(encoding="utf-8"))
        self.assertEqual(rp_cfg["release-type"], "python")
        self.assertEqual(rp_cfg["package-name"], "swe-ai-bench")
        self.assertIs(rp_cfg.get("include-component-in-tag"), False)
        self.assertTrue(rp_cfg["include-v-in-tag"])
        self.assertTrue(rp_cfg["draft"])
        self.assertIs(rp_cfg.get("force-tag-creation"), True)

        root_extras = rp_cfg.get("extra-files", [])
        pkg_extras = rp_cfg.get("packages", {}).get(".", {}).get("extra-files", [])
        self.assertNotIn("src/swe_ai_bench/__init__.py", root_extras)
        self.assertNotIn("src/swe_ai_bench/__init__.py", pkg_extras)

    def test_version_resolves_from_importlib_metadata_without_pyproject(self) -> None:
        from swe_ai_bench import _resolve_version

        with tempfile.TemporaryDirectory() as tmp:
            site_init = Path(tmp) / "site-packages" / "swe_ai_bench" / "__init__.py"
            site_init.parent.mkdir(parents=True)
            site_init.write_text("", encoding="utf-8")

            with patch("importlib.metadata.version", return_value="9.8.7") as mock_ver:
                self.assertEqual(_resolve_version(module_file=site_init), "9.8.7")
                mock_ver.assert_called_once_with("swe-ai-bench")

            unrelated_pyproj = Path(tmp) / "pyproject.toml"
            unrelated_pyproj.write_text('[project]\nname = "other-pkg"\nversion = "0.0.1"\n', encoding="utf-8")
            with patch("importlib.metadata.version", return_value="9.8.7") as mock_ver:
                self.assertEqual(_resolve_version(module_file=site_init), "9.8.7")
                mock_ver.assert_called_once_with("swe-ai-bench")

    def test_release_workflow_contracts_zero_pypi_zero_homebrew(self) -> None:
        wf_path = REPO_ROOT / ".github" / "workflows" / "release.yml"
        self.assertTrue(wf_path.is_file(), "Missing .github/workflows/release.yml")
        text = wf_path.read_text(encoding="utf-8")

        # Zero PyPI or Homebrew publishing
        lowered = text.lower()
        for forbidden in ("twine", "uv publish", "pypi", "homebrew", "brew install", "homebrew_tap_token"):
            self.assertNotIn(forbidden, lowered, f"Forbidden distribution reference: {forbidden}")

        # Required jobs and steps
        for required in (
            "release-please:",
            "verify-release:",
            "publish:",
            "smoke-test:",
            "trigger-prebaked-images:",
            "googleapis/release-please-action@v4",
            "python-version: '3.14'",
            "make verify && make eval",
            "astral-sh/setup-uv@v7",
            "uv build --sdist --wheel",
            "swe-ai-bench-${TAG}.zip",
            "checksums.txt",
            "anchore/sbom-action/download-syft@v0",
            "actions/attest-build-provenance@v4",
            "gh release upload",
            "--clobber",
            "scripts/release_notes.py",
            "--publish",
            "gh release edit",
            "--draft=false",
            "ubuntu-latest",
            "macos-latest",
            "swe-ai-bench --version",
            "gcp_configured",
            "./.github/workflows/prebake-images.yml",
            "secrets: inherit",
        ):
            self.assertIn(required, text, f"Missing required release.yml token: {required}")

        # Must never reference secrets.* in job-level if:
        self.assertIsNone(re.search(r"^\s*if:.*secrets\.", text, re.MULTILINE))
        self.assertNotIn("vars.GCP_", text)

    def test_release_notes_workflow_tag_guard(self) -> None:
        wf_path = REPO_ROOT / ".github" / "workflows" / "release-notes.yml"
        self.assertTrue(wf_path.is_file(), "Missing .github/workflows/release-notes.yml")
        text = wf_path.read_text(encoding="utf-8")
        self.assertIn("workflow_dispatch:", text)
        self.assertIn("scripts/release_notes.py", text)
        self.assertRegex(text, r"\^v\[0-9\]")

    def test_prebake_workflow_secrets_and_smoke_gates(self) -> None:
        wf_path = REPO_ROOT / ".github" / "workflows" / "prebake-images.yml"
        self.assertTrue(wf_path.is_file(), "Missing .github/workflows/prebake-images.yml")
        text = wf_path.read_text(encoding="utf-8")

        self.assertNotIn("vars.GCP_", text)
        self.assertIsNone(re.search(r"^\s*if:.*secrets\.", text, re.MULTILINE))
        for secret_ref in (
            "secrets.GCP_WIF_PROVIDER",
            "secrets.GCP_SERVICE_ACCOUNT",
            "secrets.GCP_ARTIFACT_REGISTRY",
            "secrets.GCP_PROJECT_ID",
        ):
            self.assertIn(secret_ref, text)

        for required in (
            "0 3 * * *",
            "workflow_call:",
            "workflow_dispatch:",
            "google-github-actions/auth@v2",
            "scripts/check_harness_versions.py",
            "gcloud builds submit",
            "id -u | grep -qx 1000",
            "machineType: E2_HIGHCPU_8",
            "logging: CLOUD_LOGGING_ONLY",
            "prebake-staging",
            "SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON=",
            "claude_changed",
            "agy_changed",
            "release_promoted",
            ":latest",
        ):
            self.assertIn(required, text)
        self.assertNotIn("$(id -u)", text)
        self.assertNotIn("/usr/local/bin/entrypoint.sh env SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON=", text)
        self.assertIn("printf '%s' \"$CLI_VER\"", text)
        self.assertIn("CUSTOM_IMAGE_TAG", text)
        self.assertIn("RELEASE_TAG", text)
        self.assertIn("|| 'false'", text)
        readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("swe_ai_bench-*.whl", readme_text)
        self.assertIn("swe_ai_bench-1.8.0-py3-none-any.whl", readme_text)
        self.assertNotIn("swe-ai-bench-*.whl", readme_text)

    def test_release_notes_gemini_fallback_and_scrubber(self) -> None:
        rn_path = SCRIPTS_DIR / "release_notes.py"
        self.assertTrue(rn_path.is_file(), "Missing scripts/release_notes.py")
        rn = _load_script_module("release_notes_test", rn_path)

        self.assertEqual(rn.DEFAULT_MODEL, "gemini-4-hydrogen")
        self.assertEqual(rn.HTTP_TIMEOUT_S, 60)
        self.assertEqual(rn.HTTP_RETRIES, 2)
        self.assertTrue(rn.GEMINI_URL.startswith("https://generativelanguage.googleapis.com"))
        for expected_tag in (
            "Miner",
            "Slicer",
            "Runner",
            "Sandbox",
            "Telemetry",
            "Report",
            "CLI",
            "Cloud",
            "Release",
            "Docs",
            "CI",
        ):
            self.assertIn(expected_tag, rn.TAGS)

        commits = [
            rn.Commit(
                sha="11111112222222",
                subject="feat(cloud): add Cloud Build remote runner",
                body="",
                files=["src/swe_ai_bench/cloud.py"],
            ),
            rn.Commit(
                sha="33333334444444",
                subject="fix(sandbox): prevent symlink leak",
                body="",
                files=["src/swe_ai_bench/sandbox.py"],
            ),
            rn.Commit(
                sha="55555556666666",
                subject="chore(ci): update lint config",
                body="",
                files=[".github/workflows/sdlc-ci.yml"],
            ),
        ]

        # 1. Mocked Gemini success
        fake_payload = {
            "output_text": json.dumps(
                {
                    "highlights": [
                        {"tag": "Cloud", "text": "Run benchmark sweeps on Google Cloud Build.", "commits": ["1111111"]}
                    ],
                    "breaking_changes": [],
                    "features": [
                        {"tag": "Cloud", "text": "Add Cloud Build remote runner backend.", "commits": ["1111111"]}
                    ],
                    "fixes": [
                        {"tag": "Sandbox", "text": "Block symlink escape in sandbox setup.", "commits": ["3333333"]}
                    ],
                    "improvements": [],
                    "security": [],
                }
            )
        }
        notes, label = rn.build_notes(
            commits,
            model=rn.DEFAULT_MODEL,
            api_key="AIzaDummyKeyForTest1234567890",
            post=lambda _u, _b, _h: json.dumps(fake_payload).encode("utf-8"),
        )
        self.assertEqual(label, "gemini-4-hydrogen")
        md = rn.render(
            notes,
            repo="cc4i/swe-ai-bench",
            prev="v1.7.0",
            tag="v1.8.0",
            version="1.8.0",
            model_label=label,
            full_shas={c.short: c.sha for c in commits},
        )
        self.assertIn("## Highlights", md)
        self.assertIn("**[Cloud]**", md)
        self.assertTrue(md.rstrip().endswith("**Full Changelog**: https://github.com/cc4i/swe-ai-bench/compare/v1.7.0...v1.8.0"))

        # 2. Gemini HTTP 503 outage -> deterministic fallback
        def _fail_post(_u: str, _b: bytes, _h: dict[str, str]) -> bytes:
            raise urllib.error.HTTPError("https://generativelanguage.googleapis.com", 503, "Unavailable", {}, None)

        with patch.object(rn, "_sleep", lambda _s: None):
            fb_notes, fb_label = rn.build_notes(
                commits, model=rn.DEFAULT_MODEL, api_key="AIzaDummyKeyForTest1234567890", post=_fail_post
            )
        self.assertEqual(fb_label, "fallback")
        fb_md = rn.render(
            fb_notes,
            repo="cc4i/swe-ai-bench",
            prev="v1.7.0",
            tag="v1.8.0",
            version="1.8.0",
            model_label=fb_label,
            full_shas={c.short: c.sha for c in commits},
        )
        self.assertIn("## New Features", fb_md)
        self.assertIn("**[Cloud]**", fb_md)
        self.assertNotIn("update lint config", fb_md)
        self.assertTrue(fb_md.rstrip().endswith("**Full Changelog**: https://github.com/cc4i/swe-ai-bench/compare/v1.7.0...v1.8.0"))

        # 3. Unset GEMINI_API_KEY -> deterministic fallback
        no_key_notes, no_key_label = rn.build_notes(commits, model=rn.DEFAULT_MODEL, api_key="")
        self.assertEqual(no_key_label, "fallback")
        self.assertTrue(no_key_notes.sections["features"])

        # 4. Scrubber rejects leaked workstation paths & tokens in Gemini output and scrubs fallback
        leaked_home = "/" + "Users" + "/alice/secret-repo"
        leaked_linux_home = "/" + "home" + "/bob/token"
        leaked_token = "AIzaSy" + "A" * 33
        dirty_payload = {
            "output_text": json.dumps(
                {
                    "highlights": [
                        {"tag": "Cloud", "text": f"Reads {leaked_home} and {leaked_token}", "commits": ["1111111"]}
                    ],
                    "breaking_changes": [],
                    "features": [],
                    "fixes": [],
                    "improvements": [],
                    "security": [],
                }
            )
        }
        clean_notes, clean_label = rn.build_notes(
            commits,
            model=rn.DEFAULT_MODEL,
            api_key=leaked_token,
            post=lambda _u, _b, _h: json.dumps(dirty_payload).encode("utf-8"),
        )
        self.assertEqual(clean_label, "fallback")

        dirty_commit = rn.Commit(
            sha="77777778888888",
            subject=f"fix(cli): scrub {leaked_home} and {leaked_linux_home} and ghp_{'x' * 36}",
            body="",
            files=["src/swe_ai_bench/cli.py"],
        )
        scrubbed_notes = rn.fallback_notes([dirty_commit])
        scrubbed_md = rn.render(
            scrubbed_notes,
            repo="cc4i/swe-ai-bench",
            prev="v1.7.0",
            tag="v1.8.0",
            version="1.8.0",
            model_label="fallback",
            full_shas={dirty_commit.short: dirty_commit.sha},
        )
        self.assertNotIn(leaked_home, scrubbed_md)
        self.assertNotIn(leaked_linux_home, scrubbed_md)
        self.assertNotIn("ghp_", scrubbed_md)
        self.assertIn("[REDACTED]", scrubbed_md)

    def test_release_notes_cli_dry_run_on_temp_git_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp)
            env = {
                **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
                "GEMINI_API_KEY": "",
            }
            subprocess.run(["git", "init"], cwd=repo_dir, env=env, check=True, capture_output=True)
            (repo_dir / "README.md").write_text("hello\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=repo_dir, env=env, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "chore: init"], cwd=repo_dir, env=env, check=True, capture_output=True)
            subprocess.run(["git", "tag", "v1.7.0"], cwd=repo_dir, env=env, check=True, capture_output=True)
            (repo_dir / "cloud.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "cloud.py"], cwd=repo_dir, env=env, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "feat(cloud): add worker"], cwd=repo_dir, env=env, check=True, capture_output=True)
            subprocess.run(["git", "tag", "v1.8.0"], cwd=repo_dir, env=env, check=True, capture_output=True)

            res = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "release_notes.py"), "--tag", "v1.8.0", "--repo", "cc4i/swe-ai-bench", "--dry-run"],
                cwd=repo_dir,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("**[Cloud]**", res.stdout)
            self.assertTrue(
                res.stdout.rstrip().endswith("**Full Changelog**: https://github.com/cc4i/swe-ai-bench/compare/v1.7.0...v1.8.0")
            )

            # Invalid tag must fail closed with exit 2
            bad_res = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "release_notes.py"), "--tag", "main; rm -rf /", "--dry-run"],
                cwd=repo_dir,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(bad_res.returncode, 2)

            # Publish mode calls gh release edit with temp notes file
            rn = _load_script_module("release_notes_publish_test", SCRIPTS_DIR / "release_notes.py")
            calls: list[list[str]] = []
            orig_cwd = os.getcwd()
            try:
                os.chdir(repo_dir)

                def fake_run(cmd, *args, **kwargs):
                    if cmd[:3] == ["gh", "release", "edit"]:
                        calls.append(list(cmd))
                        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                    return real_run(cmd, *args, **kwargs)

                real_run = subprocess.run
                with patch.object(rn.subprocess, "run", side_effect=fake_run), patch.dict(
                    os.environ, {"GEMINI_API_KEY": ""}
                ):
                    rc = rn.main(["--tag", "v1.8.0", "--repo", "cc4i/swe-ai-bench", "--publish"])
                self.assertEqual(rc, 0)
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0][:5], ["gh", "release", "edit", "v1.8.0", "--repo"])
            finally:
                os.chdir(orig_cwd)

    def test_check_harness_versions_isolation_sec11_and_oci_diff(self) -> None:
        chv_path = SCRIPTS_DIR / "check_harness_versions.py"
        self.assertTrue(chv_path.is_file(), "Missing scripts/check_harness_versions.py")
        chv = _load_script_module("check_harness_versions_test", chv_path)

        # SEC-11: AGY_VERSION_URL must be constrained to https://antigravity.google/...
        with self.assertRaises(ValueError):
            chv.validate_agy_version_url("https://evil.example.com/install.sh")
        with self.assertRaises(ValueError):
            chv.validate_agy_version_url("http://antigravity.google/cli/install.sh")
        self.assertEqual(
            chv.validate_agy_version_url("https://antigravity.google/cli/install.sh"),
            "https://antigravity.google/cli/install.sh",
        )

        # Mock HTTP responses: claude=2.1.0, codex=0.9.0, agy times out -> isolated check_errors["agy"]
        def fake_fetch(url: str) -> bytes:
            if "@anthropic-ai/claude-code" in url:
                return json.dumps({"version": "2.1.0"}).encode("utf-8")
            if "@openai/codex" in url:
                return json.dumps({"version": "0.9.0"}).encode("utf-8")
            raise TimeoutError("agy timed out")

        # Mock AR OCI labels: claude is 2.0.0 (stale -> rebuild), codex is 0.9.0 (matches -> skip)
        def fake_describe(image_uri: str) -> str | None:
            if "harness-claude" in image_uri:
                return "2.0.0"
            if "harness-codex" in image_uri:
                return "0.9.0"
            return None

        matrix = chv.check_versions(
            registry="us-central1-docker.pkg.dev/example-proj/swe-ai-bench",
            fetch=fake_fetch,
            describe_oci_version=fake_describe,
        )
        self.assertEqual(matrix["versions"], {"claude": "2.1.0", "codex": "0.9.0"})
        self.assertEqual(matrix["rebuild_harnesses"], ["claude"])
        self.assertEqual(matrix["check_errors"], {"agy": "check_failed"})

    def test_describe_ar_oci_version_v2_manifest_and_sec11(self) -> None:
        chv = _load_script_module("check_harness_versions_ar_v2_test", SCRIPTS_DIR / "check_harness_versions.py")

        calls: list[tuple[str, str]] = []

        def fake_http_get(url: str, headers: dict[str, str]) -> bytes:
            calls.append((url, headers.get("Authorization", "")))
            if url.endswith("/manifests/latest"):
                return json.dumps(
                    {
                        "schemaVersion": 2,
                        "mediaType": "application/vnd.oci.image.index.v1+json",
                        "manifests": [
                            {
                                "digest": "sha256:" + ("a" * 64),
                                "platform": {"os": "linux", "architecture": "amd64"},
                            }
                        ],
                    }
                ).encode("utf-8")
            if url.endswith("/manifests/" + "sha256:" + ("a" * 64)):
                return json.dumps(
                    {
                        "schemaVersion": 2,
                        "config": {"digest": "sha256:" + ("b" * 64)},
                    }
                ).encode("utf-8")
            if url.endswith("/blobs/" + "sha256:" + ("b" * 64)):
                return json.dumps(
                    {
                        "config": {
                            "Labels": {
                                "org.opencontainers.image.version": "2.1.346",
                            }
                        }
                    }
                ).encode("utf-8")
            raise AssertionError(f"Unexpected URL: {url}")

        cfg = chv._fetch_ar_oci_config(
            "us-central1-docker.pkg.dev/demo-proj/swe-ai-bench/harness-claude:latest",
            token="tok-123",
            http_get=fake_http_get,
        )
        self.assertEqual(chv.extract_oci_version(cfg), "2.1.346")
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(auth == "Bearer tok-123" for _, auth in calls))

        # Non-docker.pkg.dev hosts and single-segment AR URIs rejected fail-closed
        with self.assertRaises(ValueError):
            chv._fetch_ar_oci_config(
                "evil.example.com/demo-proj/swe-ai-bench/harness-claude:latest",
                token="tok-123",
                http_get=fake_http_get,
            )
        with self.assertRaises(ValueError):
            chv._parse_ar_image_uri("us-central1-docker.pkg.dev/orphan:latest")

        # Malformed digest rejected fail-closed and subprocess.run enforces HTTP_TIMEOUT_S
        with patch.object(
            chv.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(["gcloud"], 0, stdout="tok-123\n", stderr=""),
        ) as mock_sub:
            chv._fetch_ar_oci_config(
                "us-central1-docker.pkg.dev/demo-proj/swe-ai-bench/harness-claude:latest",
                http_get=fake_http_get,
            )
            self.assertEqual(mock_sub.call_args.kwargs.get("timeout"), chv.HTTP_TIMEOUT_S)

        with self.assertRaises(ValueError):
            chv._parse_npm_version(b'{"version": "1.0.0\\nmalicious: true"}')
        with self.assertRaises(ValueError):
            chv._parse_agy_version(b'{"version": "1.0.0 rm -rf /"}')
        with patch.object(
            chv.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(["gcloud"], 0, stdout="{}", stderr=""),
        ) as mock_desc:
            chv.describe_ar_oci_version("us-central1-docker.pkg.dev/demo-proj/swe-ai-bench/harness-claude:latest")
            self.assertEqual(mock_desc.call_args.kwargs.get("timeout"), chv.HTTP_TIMEOUT_S)

    def test_check_harness_versions_agy_bootstrap_manifest_resolution(self) -> None:
        chv = _load_script_module("check_harness_versions_agy_test", SCRIPTS_DIR / "check_harness_versions.py")

        # 1. Live bootstrapper pattern: install.sh sets DOWNLOAD_BASE_URL without embedding VERSION=
        calls: list[str] = []

        def bootstrap_fetch(url: str) -> bytes:
            calls.append(url)
            if url == "https://antigravity.google/cli/install.sh":
                return (
                    '#!/bin/bash\nDOWNLOAD_BASE_URL="https://antigravity-cli-auto-updater-974169037036.us-central1.run.app"\n'
                    'MANIFEST_URL="$DOWNLOAD_BASE_URL/manifests/$platform.json"\n'
                ).encode("utf-8")
            if url == "https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests/linux_amd64.json":
                return json.dumps({"version": "1.5.30", "url": "https://example.invalid/cli.tar.gz"}).encode("utf-8")
            if "@anthropic-ai/claude-code" in url:
                return json.dumps({"version": "2.1.0"}).encode("utf-8")
            if "@openai/codex" in url:
                return json.dumps({"version": "0.9.0"}).encode("utf-8")
            raise AssertionError(f"Unexpected URL: {url}")

        matrix = chv.check_versions(
            fetch=bootstrap_fetch,
            describe_oci_version=lambda _img: None,
        )
        self.assertEqual(matrix["check_errors"], {})
        self.assertEqual(matrix["versions"]["agy"], "1.5.30")
        self.assertIn(
            "https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests/linux_amd64.json",
            calls,
        )

        # 2. SEC-11 rejects non-allowlisted DOWNLOAD_BASE_URL in bootstrapper script
        def evil_bootstrap_fetch(url: str) -> bytes:
            if url == "https://antigravity.google/cli/install.sh":
                return b'#!/bin/bash\nDOWNLOAD_BASE_URL="https://evil.example.com"\n'
            raise AssertionError(f"SEC-11 must block fetch to {url}")

        with self.assertRaises(ValueError):
            chv.resolve_upstream_version("agy", fetch=evil_bootstrap_fetch, agy_url="https://antigravity.google/cli/install.sh")
        evil_matrix = chv.check_versions(harnesses=("agy",), fetch=evil_bootstrap_fetch)
        self.assertEqual(evil_matrix["check_errors"], {"agy": "check_failed"})

        # 3. Direct JSON and inline VERSION= payloads parse directly without a second fetch
        direct_calls: list[str] = []

        def json_fetch(url: str) -> bytes:
            direct_calls.append(url)
            return json.dumps({"version": "1.6.0"}).encode("utf-8")

        self.assertEqual(
            chv.resolve_upstream_version("agy", fetch=json_fetch, agy_url="https://antigravity.google/cli/install.sh"),
            "1.6.0",
        )
        self.assertEqual(len(direct_calls), 1)

        inline_calls: list[str] = []

        def inline_fetch(url: str) -> bytes:
            inline_calls.append(url)
            return b'#!/bin/bash\nVERSION="1.6.1"\n'

        self.assertEqual(
            chv.resolve_upstream_version("agy", fetch=inline_fetch, agy_url="https://antigravity.google/cli/install.sh"),
            "1.6.1",
        )
        self.assertEqual(len(inline_calls), 1)

    def test_dockerfiles_and_litellm_models_contract(self) -> None:
        base_df = (REPO_ROOT / "docker" / "Dockerfile.base").read_text(encoding="utf-8")
        self.assertIn("FROM python:3.14-slim-bookworm", base_df)
        self.assertIn("USER bench", base_df)
        self.assertIn("1000", base_df)
        for pkg in (
            "git",
            "patch",
            "diffutils",
            "make",
            "build-essential",
            "pkg-config",
            "procps",
            "lsof",
            "tini",
            "ripgrep",
            "fd-find",
            "findutils",
            "grep",
            "bash",
            "coreutils",
            "sed",
            "gawk",
            "jq",
            "file",
            "tree",
            "less",
            "bc",
            "xxd",
            "tar",
            "gzip",
            "unzip",
            "xz-utils",
            "ca-certificates",
            "curl",
            "openssh-client",
            "GOTOOLCHAIN=auto",
            "mise",
            "GOMODCACHE=/home/bench/.cache/go-mod",
            "CARGO_HOME=/home/bench/.cache/cargo",
            "MISE_DATA_DIR=/home/bench/.cache/mise",
            "UV_CACHE_DIR=/home/bench/.cache/uv",
            "entrypoint.sh",
        ):
            self.assertIn(pkg, base_df, f"Missing {pkg} in Dockerfile.base")
        self.assertTrue(base_df.strip().endswith("USER bench") or "USER bench" in base_df.splitlines()[-5:])

        for child, expected_install in (
            ("Dockerfile.claude", "@anthropic-ai/claude-code"),
            ("Dockerfile.codex", "@openai/codex"),
            ("Dockerfile.agy", "https://antigravity.google/cli/install.sh"),
        ):
            content = (REPO_ROOT / "docker" / child).read_text(encoding="utf-8")
            self.assertIn("ARG BASE_IMAGE", content)
            self.assertIn("FROM ${BASE_IMAGE}", content)
            self.assertIn("USER root", content)
            self.assertIn(expected_install, content)
            for label in (
                "org.opencontainers.image.version",
                "swe_ai_bench.harness",
                "swe_ai_bench.harness_version",
                "swe_ai_bench.package_version",
            ):
                self.assertIn(label, content)
            self.assertLess(content.index("USER root"), content.rindex("USER bench"))

        claude_df = (REPO_ROOT / "docker" / "Dockerfile.claude").read_text(encoding="utf-8")
        self.assertIn("/opt/litellm-venv", claude_df)
        self.assertIn("/etc/swe-ai-bench/litellm-models.yaml", claude_df)

        agy_df = (REPO_ROOT / "docker" / "Dockerfile.agy").read_text(encoding="utf-8")
        self.assertIn("/usr/local/bin/agy", agy_df)
        self.assertIn("--dir /usr/local/bin", agy_df)
        self.assertNotIn("AGY_INSTALL_DIR=", agy_df)

        litellm_yaml = (REPO_ROOT / "docker" / "litellm-models.default.yaml").read_text(encoding="utf-8")
        for model_alias in ("gemini-4-neon-medium", "gemini-4-neon-high", "opus-5.5-high"):
            self.assertIn(model_alias, litellm_yaml)
        self.assertIn("os.environ/", litellm_yaml)
        self.assertNotIn("AIza", litellm_yaml)
        self.assertNotIn("sk-ant-", litellm_yaml)

    def test_entrypoint_live_bash_exit_wipe_and_exit_code_preservation(self) -> None:
        ep_path = REPO_ROOT / "docker" / "entrypoint.sh"
        self.assertTrue(ep_path.is_file(), "Missing docker/entrypoint.sh")
        ep_text = ep_path.read_text(encoding="utf-8")

        self.assertIn("set +x", ep_text)
        self.assertIn("/dev/shm/swe-ai-bench-creds", ep_text)
        self.assertIn("0700", ep_text)
        self.assertIn("CODEX_HOME", ep_text)
        self.assertIn('DOT_GEMINI=".gemini"', ep_text)
        self.assertNotIn("." + "gemini/", ep_text)
        self.assertIn("swe_ai_bench.cloud_schemas", ep_text)
        self.assertIn("--materialize-env", ep_text)
        self.assertIn("unset SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON", ep_text)
        self.assertIn("ANTHROPIC_API_KEY", ep_text)
        self.assertIn("trap ", ep_text)
        self.assertIn("EXIT", ep_text)
        self.assertNotIn('exec "$@"\n', ep_text)
        self.assertNotIn("exec $@", ep_text)

        # Live bash test using stub swe_ai_bench.cloud_schemas on PYTHONPATH
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            stub_pkg = tmp_path / "stub_py" / "swe_ai_bench"
            stub_pkg.mkdir(parents=True)
            (stub_pkg / "__init__.py").write_text("", encoding="utf-8")
            (stub_pkg / "cloud_schemas.py").write_text(
                """import json, os, sys
from pathlib import Path
if "--materialize-env" in sys.argv:
    env_json = os.environ.get("SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON", "")
    data = json.loads(env_json)
    home = Path(os.environ["HOME"])
    for f in data.get("files", []):
        target = home / f["rel_path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(target.parent, 0o700)
        target.write_text("secret-file-body", encoding="utf-8")
        os.chmod(target, 0o600)
    for k, v in data.get("env_vars", {}).items():
        print(f"export {k}='{v}'")
    if data.get("harness"):
        print(f"export SWE_AI_BENCH_CREDENTIAL_HARNESS='{data['harness']}'")
    if data.get("mode"):
        print(f"export SWE_AI_BENCH_CREDENTIAL_MODE='{data['mode']}'")
    if data.get("harness") == "claude" and data.get("mode") == "oauth-token":
        print("unset ANTHROPIC_API_KEY")
""",
                encoding="utf-8",
            )

            creds_dir = tmp_path / "shm_creds"
            probe_out = tmp_path / "probe.json"
            envelope = {
                "schema_version": "1",
                "harness": "claude",
                "mode": "oauth-token",
                "env_vars": {"CLAUDE_CODE_OAUTH_TOKEN": "tok-123"},
                "files": [{"rel_path": ".codex/auth.json", "content_b64": "e30=", "mode_octal": "0600"}],
            }
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "PYTHONPATH": str(tmp_path / "stub_py"),
                "SWE_AI_BENCH_CREDS_DIR": str(creds_dir),
                "SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON": json.dumps(envelope),
                "ANTHROPIC_API_KEY": "stale-conflicting-key",
                "CODEX_HOME": "/should/not/leak",
            }
            child_script = (
                "import json, os, pathlib, sys; "
                "p = pathlib.Path(os.environ['HOME']) / '.codex' / 'auth.json'; "
                "pathlib.Path(sys.argv[1]).write_text(json.dumps({"
                "'home': os.environ.get('HOME'), "
                "'codex_home': os.environ.get('CODEX_HOME'), "
                "'env_json': os.environ.get('SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON'), "
                "'anthropic': os.environ.get('ANTHROPIC_API_KEY'), "
                "'oauth': os.environ.get('CLAUDE_CODE_OAUTH_TOKEN'), "
                "'file_exists': p.is_file(), "
                "'file_mode': oct(p.stat().st_mode & 0o777) if p.is_file() else None"
                "})); "
                "sys.exit(42)"
            )
            res = subprocess.run(
                ["bash", str(ep_path), sys.executable, "-c", child_script, str(probe_out)],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 42, res.stderr)
            observed = json.loads(probe_out.read_text(encoding="utf-8"))
            self.assertEqual(observed["home"], str(creds_dir))
            self.assertIsNone(observed["codex_home"])
            self.assertIsNone(observed["env_json"])
            self.assertIsNone(observed["anthropic"])
            self.assertEqual(observed["oauth"], "tok-123")
            self.assertTrue(observed["file_exists"])
            self.assertEqual(observed["file_mode"], "0o600")
            self.assertFalse(creds_dir.exists(), "EXIT trap must wipe creds dir")

            for harness_name, expect_codex in (("agy", None), ("codex", str(creds_dir / ".codex"))):
                probe_h = tmp_path / f"probe_{harness_name}.json"
                h_env = {
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "PYTHONPATH": str(tmp_path / "stub_py"),
                    "SWE_AI_BENCH_CREDS_DIR": str(creds_dir),
                    "SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON": json.dumps(
                        {"schema_version": "1", "harness": harness_name, "mode": "api-key", "env_vars": {}, "files": []}
                    ),
                    "CODEX_HOME": "/should/not/leak",
                }
                res_h = subprocess.run(
                    ["bash", str(ep_path), sys.executable, "-c", child_script, str(probe_h)],
                    env=h_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(res_h.returncode, 42, res_h.stderr)
                obs_h = json.loads(probe_h.read_text(encoding="utf-8"))
                self.assertEqual(obs_h["codex_home"], expect_codex, f"harness={harness_name}")
                self.assertFalse(creds_dir.exists())

    def test_no_legacy_tokens_or_forbidden_literals_in_owned_files(self) -> None:
        owned = [
            REPO_ROOT / "pyproject.toml",
            REPO_ROOT / "src" / "swe_ai_bench" / "__init__.py",
            REPO_ROOT / ".release-please-manifest.json",
            REPO_ROOT / "release-please-config.json",
            REPO_ROOT / "scripts" / "release_notes.py",
            REPO_ROOT / "scripts" / "check_harness_versions.py",
            REPO_ROOT / ".github" / "workflows" / "release.yml",
            REPO_ROOT / ".github" / "workflows" / "release-notes.yml",
            REPO_ROOT / ".github" / "workflows" / "prebake-images.yml",
            REPO_ROOT / "docker" / "Dockerfile.base",
            REPO_ROOT / "docker" / "Dockerfile.claude",
            REPO_ROOT / "docker" / "Dockerfile.codex",
            REPO_ROOT / "docker" / "Dockerfile.agy",
            REPO_ROOT / "docker" / "litellm-models.default.yaml",
            REPO_ROOT / "docker" / "entrypoint.sh",
            Path(__file__),
        ]
        legacy_gemini = "." + "gemini/"
        legacy_claude2 = "claude" + "-2"
        users_prefix = "/" + "Users/"
        for path in owned:
            self.assertTrue(path.is_file(), f"Missing owned file: {path}")
            content = path.read_text(encoding="utf-8")
            self.assertNotIn(legacy_gemini, content, f"Forbidden literal in {path}")
            self.assertNotIn(legacy_claude2, content, f"Forbidden literal in {path}")
            self.assertNotIn(users_prefix, content, f"Forbidden literal in {path}")


if __name__ == "__main__":
    unittest.main()
