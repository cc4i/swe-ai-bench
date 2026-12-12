import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from swe_ai_bench.adapters import (
    AntigravityAdapter,
    BaseToolAdapter,
    ClaudeCodeAdapter,
    CodexAdapter,
    CommandTemplateAdapter,
)
from swe_ai_bench.sandbox import WorktreeSandbox, _clean_git_env


def _init_repo(repo_dir: Path) -> str:
    git_env = _clean_git_env()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, env=git_env, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, env=git_env, check=True)
    subprocess.run(["git", "config", "user.name", "Test Bot"], cwd=repo_dir, env=git_env, check=True)
    (repo_dir / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, env=git_env, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, env=git_env, check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, env=git_env, check=True, capture_output=True, text=True
    ).stdout.strip()


class TestIsolationAndAdaptersV16(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="swe_iso_v16_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_antigravity_adapter_isolation_flags_and_child_env_brain_dir(self) -> None:
        agy = AntigravityAdapter()
        cmd_default, _ = agy.build_command_and_env(prompt="Fix bug", model="opus-5.5-high")
        self.assertNotIn("--disable-slash-commands", cmd_default)

        cmd_iso, _ = agy.build_command_and_env(
            prompt="Fix bug",
            model="opus-5.5-high",
            isolate_global_config=True,
            sandbox_isolation="full",
        )
        self.assertIn("--disable-slash-commands", cmd_iso)

        # execute() reads ANTIGRAVITY_BRAIN_DIR from child env (extra_env), not parent os.environ
        wt = self.tmp_dir / "wt_agy"
        wt.mkdir()
        child_brain = self.tmp_dir / "child_brain"
        child_brain.mkdir()
        new_transcript = child_brain / "conv-child-1" / ".system_generated" / "logs" / "transcript.jsonl"
        script = (
            "import json, pathlib; "
            f"p = pathlib.Path({str(new_transcript)!r}); "
            "p.parent.mkdir(parents=True, exist_ok=True); "
            "p.write_text(json.dumps({'step_index': 1, 'type': 'PLANNER_RESPONSE', 'status': 'DONE'}) + '\\n')"
        )
        with patch.object(
            AntigravityAdapter,
            "build_command_and_env",
            return_value=(
                [sys.executable, "-c", script],
                {**os.environ, "ANTIGRAVITY_BRAIN_DIR": str(child_brain)},
            ),
        ):
            res = agy.execute(
                worktree_path=wt,
                prompt="p",
                model="opus-5.5-high",
                timeout_seconds=5,
                stream_progress=False,
                isolate_global_config=True,
            )
        self.assertEqual(res["transcript_path"], str(new_transcript))

    def test_claude_adapter_stream_json_and_isolation_flags(self) -> None:
        claude = ClaudeCodeAdapter()
        cmd_base, env_base = claude.build_command_and_env(prompt="Fix bug", model="claude-opus-5-5")
        self.assertEqual(
            cmd_base,
            [
                "claude",
                "-p",
                "Fix bug",
                "--model",
                "claude-opus-5-5",
                "--output-format",
                "stream-json",
                "--verbose",
                "--dangerously-skip-permissions",
            ],
        )
        self.assertEqual(env_base["ANTHROPIC_MODEL"], "claude-opus-5-5")
        self.assertEqual(env_base["CLAUDE_MODEL"], "claude-opus-5-5")

        empty_mcp = self.tmp_dir / "empty_mcp.json"
        empty_mcp.write_text('{"mcpServers":{}}\n', encoding="utf-8")

        for mode, expected_sources in (("full", ""), ("hooks", "project"), ("none", "project,local")):
            cmd_iso, _ = claude.build_command_and_env(
                prompt="Fix bug",
                model="claude-opus-5-5",
                isolate_global_config=True,
                sandbox_isolation=mode,
                mcp_config_path=empty_mcp,
            )
            self.assertIn("--disable-slash-commands", cmd_iso)
            self.assertIn("--strict-mcp-config", cmd_iso)
            idx_ss = cmd_iso.index("--setting-sources")
            self.assertEqual(cmd_iso[idx_ss + 1], expected_sources)
            idx_mcp = cmd_iso.index("--mcp-config")
            self.assertEqual(cmd_iso[idx_mcp + 1], str(empty_mcp))

        # Without mcp_config_path, --mcp-config is omitted even when isolated
        cmd_no_mcp, _ = claude.build_command_and_env(
            prompt="Fix bug",
            model="claude-opus-5-5",
            isolate_global_config=True,
            sandbox_isolation="full",
            mcp_config_path=None,
        )
        self.assertIn("--strict-mcp-config", cmd_no_mcp)
        self.assertNotIn("--mcp-config", cmd_no_mcp)

    def test_claude_adapter_session_jsonl_fallback_discovery(self) -> None:
        claude = ClaudeCodeAdapter()
        cfg_dir = self.tmp_dir / "claude_cfg"
        projects_dir = cfg_dir / "projects"
        proj_a = projects_dir / "proj-a"
        proj_b = projects_dir / "proj-b"
        proj_a.mkdir(parents=True)
        proj_b.mkdir(parents=True)

        wt_a = self.tmp_dir / "wt_claude_a"
        wt_b = self.tmp_dir / "wt_claude_b"
        wt_a.mkdir()
        wt_b.mkdir()

        # Pre-existing session log (must NOT be selected on empty stdout)
        pre_sess = proj_a / "pre-existing.jsonl"
        pre_sess.write_text(
            json.dumps({"type": "assistant", "cwd": str(wt_a), "message": {"id": "m0", "usage": {"input_tokens": 10}}}) + "\n",
            encoding="utf-8",
        )

        # Case 1: Empty stdout timeout creates session JSONL matching wt_a (while another for wt_b also exists)
        new_sess_a = proj_a / "sess-timeout-a.jsonl"
        new_sess_b = proj_b / "sess-other-b.jsonl"
        script_empty = (
            "import json, pathlib, time; "
            f"pa = pathlib.Path({str(new_sess_a)!r}); "
            f"pb = pathlib.Path({str(new_sess_b)!r}); "
            f"pa.write_text(json.dumps({{'type': 'assistant', 'cwd': {str(wt_a)!r}, 'message': {{'id': 'm1', 'usage': {{'input_tokens': 42}}}}}}) + '\\n'); "
            f"pb.write_text(json.dumps({{'type': 'assistant', 'cwd': {str(wt_b)!r}, 'message': {{'id': 'm2', 'usage': {{'input_tokens': 99}}}}}}) + '\\n'); "
            "time.sleep(5)"
        )
        with patch.object(
            ClaudeCodeAdapter,
            "build_command_and_env",
            return_value=(
                [sys.executable, "-c", script_empty],
                {**os.environ, "CLAUDE_CONFIG_DIR": str(cfg_dir)},
            ),
        ):
            res_a = claude.execute(
                worktree_path=wt_a,
                prompt="p",
                model="claude-opus-5-5",
                timeout_seconds=1,
                stream_progress=False,
                concurrent_mode=True,
            )
        self.assertTrue(res_a["timed_out"])
        self.assertEqual(res_a["transcript_path"], str(new_sess_a))

        # Second run on wt_a cannot reclaim the already-claimed session file
        with patch.object(
            ClaudeCodeAdapter,
            "build_command_and_env",
            return_value=(
                [sys.executable, "-c", "pass"],
                {**os.environ, "CLAUDE_CONFIG_DIR": str(cfg_dir)},
            ),
        ):
            res_reclaim = claude.execute(
                worktree_path=wt_a,
                prompt="p",
                model="claude-opus-5-5",
                timeout_seconds=2,
                stream_progress=False,
                concurrent_mode=True,
            )
        self.assertIsNone(res_reclaim["transcript_path"])

        # Case 2: Valid session_id on stdout with no usage locates <session_id>.jsonl; traversal ID is rejected
        sid_sess = proj_a / "sess-by-id-77.jsonl"
        script_sid = (
            "import json, pathlib; "
            f"p = pathlib.Path({str(sid_sess)!r}); "
            "p.write_text(json.dumps({'type': 'assistant', 'message': {'id': 'm3', 'usage': {'input_tokens': 77}}}) + '\\n'); "
            "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'sess-by-id-77'}))"
        )
        with patch.object(
            ClaudeCodeAdapter,
            "build_command_and_env",
            return_value=(
                [sys.executable, "-c", script_sid],
                {**os.environ, "CLAUDE_CONFIG_DIR": str(cfg_dir)},
            ),
        ):
            res_sid = claude.execute(
                worktree_path=wt_a,
                prompt="p",
                model="claude-opus-5-5",
                timeout_seconds=5,
                stream_progress=False,
            )
        self.assertEqual(res_sid["transcript_path"], str(sid_sess))

        # Unsafe traversal session_id must NOT resolve files outside projects/
        outside_json = self.tmp_dir / "escape.jsonl"
        outside_json.write_text('{"type": "assistant"}\n', encoding="utf-8")
        with patch.object(
            ClaudeCodeAdapter,
            "build_command_and_env",
            return_value=(
                [sys.executable, "-c", "import json; print(json.dumps({'type': 'system', 'session_id': '../../escape'}))"],
                {**os.environ, "CLAUDE_CONFIG_DIR": str(cfg_dir)},
            ),
        ):
            res_unsafe = claude.execute(
                worktree_path=wt_a,
                prompt="p",
                model="claude-opus-5-5",
                timeout_seconds=5,
                stream_progress=False,
            )
        self.assertIsNone(res_unsafe["transcript_path"])

        # Case 3: When stdout already includes usage, no host/session lookup is needed
        with patch.object(
            ClaudeCodeAdapter,
            "build_command_and_env",
            return_value=(
                [
                    sys.executable,
                    "-c",
                    "import json; print(json.dumps({'type': 'result', 'usage': {'input_tokens': 10, 'output_tokens': 5}}))",
                ],
                {**os.environ, "CLAUDE_CONFIG_DIR": str(cfg_dir)},
            ),
        ):
            res_has_usage = claude.execute(
                worktree_path=wt_a,
                prompt="p",
                model="claude-opus-5-5",
                timeout_seconds=5,
                stream_progress=False,
            )
        self.assertIsNone(res_has_usage["transcript_path"])

    def test_codex_adapter_rollout_fallback_discovery_and_isolation(self) -> None:
        codex = CodexAdapter()
        codex_home = self.tmp_dir / "codex_home"
        sess_day = codex_home / "sessions" / "2026" / "12" / "12"
        sess_day.mkdir(parents=True)

        wt_1 = self.tmp_dir / "wt_codex_1"
        wt_2 = self.tmp_dir / "wt_codex_2"
        wt_1.mkdir()
        wt_2.mkdir()

        # Symlinked rollout file must be skipped
        outside_rollout = self.tmp_dir / "outside_rollout.jsonl"
        outside_rollout.write_text(json.dumps({"cwd": str(wt_1)}) + "\n", encoding="utf-8")
        (sess_day / "rollout-2026-12-12T00-00-00-sym.jsonl").symlink_to(outside_rollout)

        # Case 1: thread_id emitted before timeout -> discovers matching rollout file
        rollout_tid = sess_day / "rollout-2026-12-12T00-00-01-0194-abc.jsonl"
        script_tid = (
            "import json, pathlib, sys, time; "
            f"p = pathlib.Path({str(rollout_tid)!r}); "
            "p.write_text(json.dumps({'type': 'event_msg', 'payload': {'type': 'token_count', 'info': {'total_token_usage': {'input_tokens': 500, 'cached_input_tokens': 100, 'output_tokens': 50}}}}) + '\\n'); "
            "print(json.dumps({'type': 'thread.started', 'thread_id': '0194-abc'}), flush=True); "
            "time.sleep(5)"
        )
        with patch.object(
            CodexAdapter,
            "build_command_and_env",
            return_value=(
                [sys.executable, "-c", script_tid],
                {**os.environ, "CODEX_HOME": str(codex_home)},
            ),
        ):
            res_tid = codex.execute(
                worktree_path=wt_1,
                prompt="p",
                model="gpt-5.3-codex",
                timeout_seconds=1,
                stream_progress=False,
            )
        self.assertTrue(res_tid["timed_out"])
        self.assertEqual(res_tid["transcript_path"], str(rollout_tid))

        # Case 2: Empty stdout -> matches worktree needle and ignores other worktree under concurrent lock
        rollout_wt1 = sess_day / "rollout-2026-12-12T00-00-02-empty-1.jsonl"
        rollout_wt2 = sess_day / "rollout-2026-12-12T00-00-02-empty-2.jsonl"
        script_empty = (
            "import json, pathlib, time; "
            f"p1 = pathlib.Path({str(rollout_wt1)!r}); "
            f"p2 = pathlib.Path({str(rollout_wt2)!r}); "
            f"p1.write_text(json.dumps({{'type': 'session_meta', 'payload': {{'id': 't1', 'cwd': {str(wt_1)!r}}}}}) + '\\n'); "
            f"p2.write_text(json.dumps({{'type': 'session_meta', 'payload': {{'id': 't2', 'cwd': {str(wt_2)!r}}}}}) + '\\n'); "
            "time.sleep(5)"
        )
        with patch.object(
            CodexAdapter,
            "build_command_and_env",
            return_value=(
                [sys.executable, "-c", script_empty],
                {**os.environ, "CODEX_HOME": str(codex_home)},
            ),
        ):
            res_wt1 = codex.execute(
                worktree_path=wt_1,
                prompt="p",
                model="gpt-5.3-codex",
                timeout_seconds=1,
                stream_progress=False,
                concurrent_mode=True,
            )
        self.assertEqual(res_wt1["transcript_path"], str(rollout_wt1))

    def test_custom_subclass_without_new_kwargs_and_command_template_compat(self) -> None:
        class LegacyAdapter(BaseToolAdapter):
            def build_command_and_env(self, prompt: str, model: str, extra_env: dict[str, str] | None = None):
                env = os.environ.copy()
                if extra_env:
                    env.update(extra_env)
                return [sys.executable, "-c", "print('legacy_ok')"], env

        wt = self.tmp_dir / "wt_legacy"
        wt.mkdir()
        legacy = LegacyAdapter()
        res = legacy.execute(worktree_path=wt, prompt="p", model="m", timeout_seconds=5, stream_progress=False)
        self.assertEqual(res["tool_exit_code"], 0)
        self.assertIn("legacy_ok", res["stdout"])

        tmpl = CommandTemplateAdapter("echo {model} {prompt}")
        t_cmd, _ = tmpl.build_command_and_env(
            prompt="hi",
            model="m1",
            isolate_global_config=True,
            sandbox_isolation="full",
        )
        self.assertEqual(t_cmd, ["echo", "m1", "hi"])

    def test_end_to_end_sandbox_isolation_with_symlinked_parent_and_missing_auth(self) -> None:
        repo_dir = self.tmp_dir / "repo"
        repo_dir.mkdir()
        base_sha = _init_repo(repo_dir)

        # Simulate macOS /var -> private/var style parent symlink above fake_home
        real_parent = self.tmp_dir / "real_parent"
        real_parent.mkdir()
        link_parent = self.tmp_dir / "link_parent"
        link_parent.symlink_to(real_parent)
        fake_home = link_parent / "user_home"
        fake_home.mkdir()
        # Missing ~/.gemini and missing $CODEX_HOME/auth.json must NOT crash
        missing_codex = link_parent / "missing_codex"

        # Symlinked ~/.gemini directory inside fake_home must be skipped safely
        real_outside = self.tmp_dir / "outside_gemini"
        real_outside.mkdir()
        (real_outside / "installation_id").write_text("leak", encoding="utf-8")
        (fake_home / ".gemini").symlink_to(real_outside)

        with patch("pathlib.Path.home", return_value=fake_home), patch.dict(
            os.environ, {"CODEX_HOME": str(missing_codex)}, clear=False
        ):
            with WorktreeSandbox(repo_dir, base_sha, isolation="full", isolate_global_config=True) as sb:
                assert sb.isolated_home is not None
                assert sb.isolated_codex_home is not None
                self.assertFalse((sb.isolated_home / ".gemini" / "installation_id").exists())
                self.assertFalse((sb.isolated_codex_home / "auth.json").exists())
                self.assertEqual(
                    stat.S_IMODE((sb.isolated_codex_home / "config.toml").stat().st_mode),
                    0o600,
                )

    def test_darwin_keychains_symlink_safe_exit_and_symlink_source_rejection(self) -> None:
        repo_dir = self.tmp_dir / "repo_kc"
        repo_dir.mkdir()
        base_sha = _init_repo(repo_dir)

        fake_home = self.tmp_dir / "kc_home"
        real_kc = fake_home / "Library" / "Keychains"
        real_kc.mkdir(parents=True)
        kc_file = real_kc / "login.keychain-db"
        kc_file.write_text("secret-kc", encoding="utf-8")

        with patch("pathlib.Path.home", return_value=fake_home), patch("swe_ai_bench.sandbox.sys.platform", "darwin"):
            with WorktreeSandbox(repo_dir, base_sha, isolation="full", isolate_global_config=True) as sb:
                assert sb.isolated_home is not None
                iso_lib = sb.isolated_home / "Library"
                iso_kc = iso_lib / "Keychains"
                self.assertTrue(iso_lib.is_dir())
                self.assertEqual(stat.S_IMODE(iso_lib.stat().st_mode), 0o700)
                self.assertTrue(iso_kc.is_symlink())
                self.assertEqual(Path(os.readlink(iso_kc)), real_kc)
                self.assertEqual((iso_kc / "login.keychain-db").read_text(encoding="utf-8"), "secret-kc")

        # Host Keychains must survive sandbox __exit__ completely untouched
        self.assertTrue(kc_file.is_file())
        self.assertEqual(kc_file.read_text(encoding="utf-8"), "secret-kc")

        # Symlinked source Library/Keychains must be rejected
        outside_kc = self.tmp_dir / "outside_kc"
        outside_kc.mkdir()
        (outside_kc / "other.db").write_text("nope", encoding="utf-8")
        shutil.rmtree(real_kc)
        real_kc.symlink_to(outside_kc)

        with patch("pathlib.Path.home", return_value=fake_home), patch("swe_ai_bench.sandbox.sys.platform", "darwin"):
            with WorktreeSandbox(repo_dir, base_sha, isolation="full", isolate_global_config=True) as sb:
                assert sb.isolated_home is not None
                self.assertFalse(os.path.lexists(sb.isolated_home / "Library" / "Keychains"))

    def test_toolchain_cache_env_preservation_under_isolated_agy(self) -> None:
        repo_dir = self.tmp_dir / "repo_tc"
        repo_dir.mkdir()
        base_sha = _init_repo(repo_dir)

        fake_home = self.tmp_dir / "tc_home"
        (fake_home / "go" / "pkg" / "mod").mkdir(parents=True)
        (fake_home / "Library" / "Caches" / "go-build").mkdir(parents=True)
        (fake_home / ".rustup").mkdir(parents=True)
        outside_cargo = self.tmp_dir / "outside_cargo"
        outside_cargo.mkdir()
        (fake_home / ".cargo").symlink_to(outside_cargo)

        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("GOPATH", "GOMODCACHE", "GOCACHE", "CARGO_HOME", "RUSTUP_HOME")
        }
        clean_env["GOCACHE"] = "/preset/gocache"

        with patch("pathlib.Path.home", return_value=fake_home), patch(
            "swe_ai_bench.sandbox.sys.platform", "darwin"
        ), patch.dict(os.environ, clean_env, clear=True):
            with WorktreeSandbox(repo_dir, base_sha, isolation="full", isolate_global_config=True) as sb:
                assert sb.isolated_home is not None
                assert sb.isolated_brain_dir is not None
                env_agy = sb.agent_env(base_env={"GOPATH": "/override/go"}, tool="antigravity")
                self.assertEqual(env_agy["HOME"], str(sb.isolated_home))
                self.assertEqual(env_agy["XDG_CONFIG_HOME"], str(sb.isolated_home / ".config"))
                self.assertEqual(env_agy["ANTIGRAVITY_BRAIN_DIR"], str(sb.isolated_brain_dir))
                # Explicit base_env & pre-existing os.environ are preserved
                self.assertEqual(env_agy["GOPATH"], "/override/go")
                self.assertNotIn("GOCACHE", env_agy)  # present in os.environ so not overwritten
                # Missing in both env and os.environ -> populated from real_home non-symlink dirs
                self.assertEqual(env_agy["GOMODCACHE"], str(fake_home / "go" / "pkg" / "mod"))
                self.assertEqual(env_agy["RUSTUP_HOME"], str(fake_home / ".rustup"))
                # Symlinked .cargo must NOT be populated
                self.assertNotIn("CARGO_HOME", env_agy)

                # With GOCACHE absent from os.environ too, darwin GOCACHE is populated
                os.environ.pop("GOCACHE", None)
                env_agy_2 = sb.agent_env(tool="agy")
                self.assertEqual(env_agy_2["GOPATH"], str(fake_home / "go"))
                self.assertEqual(env_agy_2["GOCACHE"], str(fake_home / "Library" / "Caches" / "go-build"))


if __name__ == "__main__":
    unittest.main()
