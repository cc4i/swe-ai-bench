"""Headless CLI Tool Adapters for Antigravity (agy), Claude Code (claude), Codex (codex), and custom commands."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import threading
import time
from typing import Any

from swe_ai_bench.models import MatrixEntry
from swe_ai_bench.sandbox import _terminate_process_group

DEFAULT_CLI_BRAIN_PARTS: tuple[str, str, str] = ("." + "gemini", "antigravity-cli", "brain")
DEFAULT_BRAIN_PARTS: tuple[str, str, str] = ("." + "gemini", "antigravity", "brain")

_CLAIMED_TRANSCRIPTS_LOCK = threading.Lock()
_CLAIMED_TRANSCRIPTS: set[str] = set()
_PLACEHOLDER_RE = re.compile(r"\{model\}|\{prompt\}")


def resolve_brain_dir(brain_dir: Path | None = None) -> Path:
    """Resolve the primary Antigravity brain directory from explicit path, env var, or default."""
    if brain_dir is not None:
        return brain_dir
    env_dir = os.environ.get("ANTIGRAVITY_BRAIN_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home().joinpath(*DEFAULT_BRAIN_PARTS)


def resolve_brain_dirs(brain_dir: Path | None = None) -> list[Path]:
    """Resolve Antigravity brain directories to scan (explicit > env var > CLI + IDE defaults)."""
    if brain_dir is not None:
        return [brain_dir]
    env_dir = os.environ.get("ANTIGRAVITY_BRAIN_DIR", "").strip()
    if env_dir:
        return [Path(env_dir).expanduser()]
    return [
        Path.home().joinpath(*DEFAULT_CLI_BRAIN_PARTS),
        Path.home().joinpath(*DEFAULT_BRAIN_PARTS),
    ]


def _summarize_tool_call(tc: dict[str, Any]) -> str:
    tname = tc.get("name", "unknown")
    args = tc.get("args") or tc.get("arguments") or {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            args = {}
    if not isinstance(args, dict):
        return tname
    detail = ""
    for key in (
        "CommandLine",
        "Path",
        "TargetFile",
        "AbsolutePath",
        "SearchPath",
        "Query",
        "toolAction",
    ):
        val = args.get(key)
        if val is not None:
            cleaned = str(val).strip().strip('"').strip().replace("\n", " ")
            if cleaned:
                detail = cleaned
                break
    if detail:
        detail_str = detail
        if "/" in detail_str and not detail_str.startswith("python") and " " not in detail_str:
            detail_str = Path(detail_str).name
        if len(detail_str) > 80:
            detail_str = detail_str[:77] + "..."
        return f"{tname}({detail_str})"
    return tname


def format_transcript_step_line(
    raw_line: str, conv_id: str, elapsed: float, max_text_len: int = 240
) -> str | None:
    """Format a single JSONL step from transcript.jsonl into a human-readable progress string with thinking & output."""
    line_s = raw_line.strip()
    if not line_s:
        return None
    try:
        data = json.loads(line_s)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    step_idx = data.get("step_index", "?")
    stype = data.get("type", "UNKNOWN")
    status = data.get("status", "")
    tool_calls = data.get("tool_calls") or []
    tools_desc: list[str] = []
    for tc in tool_calls:
        if isinstance(tc, dict) and tc.get("name"):
            tools_desc.append(_summarize_tool_call(tc))
    tools_suffix = f" | tools={tools_desc}" if tools_desc else ""
    out_lines = [
        f"  ↳ [{elapsed:5.1f}s] conv={conv_id[:8]} | Step #{step_idx} {stype} ({status}){tools_suffix}"
    ]

    thinking = str(data.get("thinking") or "").strip()
    if thinking:
        clean_think = " ".join(thinking.split())
        if max_text_len > 0 and len(clean_think) > max_text_len:
            clean_think = clean_think[:max_text_len] + "..."
        out_lines.append(f"      💭 Think: {clean_think}")

    content = str(data.get("content") or "").strip()
    if content and stype != "USER_INPUT":
        clean_content = " ".join(content.split())
        if max_text_len > 0 and len(clean_content) > max_text_len:
            clean_content = clean_content[:max_text_len] + "..."
        out_lines.append(f"      💬 Output: {clean_content}")

    return "\n".join(out_lines)


def _resolve_transcript_file(conv_dir: Path) -> Path:
    logs_dir = conv_dir / ".system_generated" / "logs"
    full_path = logs_dir / "transcript_full.jsonl"
    if full_path.exists():
        return full_path
    return logs_dir / "transcript.jsonl"


def summarize_brain_conversations(
    brain_dir: Path | None = None, limit: int = 5
) -> list[dict[str, Any]]:
    """Return a summary of the most recently active conversations across resolved Antigravity brain directories."""
    target_dirs = resolve_brain_dirs(brain_dir)
    candidates: list[tuple[float, Path, Path]] = []
    seen_dirs: set[str] = set()
    for target_dir in target_dirs:
        if not target_dir.exists() or not target_dir.is_dir():
            continue
        for child in target_dir.iterdir():
            if not child.is_dir():
                continue
            resolved_key = str(child.resolve())
            if resolved_key in seen_dirs:
                continue
            seen_dirs.add(resolved_key)
            transcript = _resolve_transcript_file(child)
            if not transcript.exists():
                continue
            try:
                mtime = transcript.stat().st_mtime
            except OSError:
                continue
            candidates.append((mtime, child, transcript))
    candidates.sort(key=lambda item: item[0], reverse=True)

    summaries: list[dict[str, Any]] = []
    for mtime, conv_dir, transcript in candidates[:limit]:
        conv_id = conv_dir.name
        total_steps = 0
        last_step_index: Any = None
        last_type = "NONE"
        last_status = "UNKNOWN"
        last_tools: list[str] = []
        last_thinking = ""
        last_output = ""
        try:
            lines = [
                ln
                for ln in transcript.read_text(encoding="utf-8", errors="ignore").splitlines()
                if ln.strip()
            ]
            total_steps = len(lines)
            last_obj: dict[str, Any] | None = None
            for raw_ln in reversed(lines):
                try:
                    parsed = json.loads(raw_ln)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    last_obj = parsed
                    break
            if last_obj is not None:
                last_step_index = last_obj.get("step_index")
                last_type = last_obj.get("type", "UNKNOWN")
                last_status = last_obj.get("status", "UNKNOWN")
                last_thinking = " ".join(str(last_obj.get("thinking") or "").split())[:160]
                last_output = " ".join(str(last_obj.get("content") or "").split())[:160]
                last_tools = [
                    _summarize_tool_call(tc)
                    for tc in (last_obj.get("tool_calls") or [])
                    if isinstance(tc, dict) and tc.get("name")
                ]
        except Exception:
            pass
        summaries.append(
            {
                "conversation_id": conv_id,
                "conv_dir": str(conv_dir.resolve()),
                "total_steps": total_steps,
                "last_step_index": last_step_index,
                "last_type": last_type,
                "last_status": last_status,
                "last_tools": last_tools,
                "last_thinking": last_thinking,
                "last_output": last_output,
                "mtime": mtime,
                "transcript_path": str(transcript),
            }
        )
    return summaries


def _worktree_needles(worktree_path: Path) -> tuple[str, ...]:
    needles: list[str] = [str(worktree_path)]
    try:
        resolved = str(worktree_path.resolve())
        if resolved not in needles:
            needles.append(resolved)
    except OSError:
        pass
    return tuple(n for n in needles if n)


class BaseToolAdapter:
    """Base adapter interface for autonomous CLI agent harnesses."""

    uses_antigravity_brain: bool = False

    def build_command_and_env(
        self, prompt: str, model: str, extra_env: dict[str, str] | None = None
    ) -> tuple[list[str], dict[str, str]]:
        raise NotImplementedError

    def execute(
        self,
        worktree_path: Path,
        prompt: str,
        model: str,
        timeout_seconds: int = 300,
        extra_env: dict[str, str] | None = None,
        stream_progress: bool = True,
        brain_dir: Path | None = None,
        step_callback: Any = None,
        concurrent_mode: bool = False,
    ) -> dict[str, Any]:
        cmd, env = self.build_command_and_env(prompt=prompt, model=model, extra_env=extra_env)
        start = time.monotonic()
        wall_start = time.time()
        brain_dirs = (
            resolve_brain_dirs(brain_dir)
            if (brain_dir is not None or self.uses_antigravity_brain)
            else []
        )
        seen_counts: dict[str, int] = {}
        pre_existing_convs: set[str] = set()
        for bdir in brain_dirs:
            if not bdir.exists() or not bdir.is_dir():
                continue
            for child in bdir.iterdir():
                if not child.is_dir():
                    continue
                conv_key = str(child.resolve())
                pre_existing_convs.add(conv_key)
                tpath = _resolve_transcript_file(child)
                if tpath.exists():
                    try:
                        seen_counts[conv_key] = len(tpath.read_bytes().splitlines())
                    except Exception:
                        seen_counts[conv_key] = 0

        try:
            proc = subprocess.Popen(
                cmd,
                cwd=worktree_path,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=(os.name == "posix"),
            )
        except FileNotFoundError as exc:
            wall_clock = round(time.monotonic() - start, 2)
            return {
                "wall_clock_seconds": wall_clock,
                "timed_out": False,
                "tool_exit_code": 127,
                "stdout": "",
                "stderr": f"CLI executable not found: {exc}",
                "transcript_path": None,
            }

        stdout_chunks: list[str] = []
        stderr_chunks: list[str] = []

        def _drain(pipe: Any, sink: list[str]) -> None:
            try:
                for line in iter(pipe.readline, ""):
                    sink.append(line)
            except Exception:
                pass
            finally:
                try:
                    pipe.close()
                except Exception:
                    pass

        t_out = threading.Thread(target=_drain, args=(proc.stdout, stdout_chunks), daemon=True)
        t_err = threading.Thread(target=_drain, args=(proc.stderr, stderr_chunks), daemon=True)
        t_out.start()
        t_err.start()

        last_heartbeat = start
        last_tick = 0.0
        timed_out = False
        full_transcript = env.get("BENCHMARK_FULL_TRANSCRIPT") in ("1", "true", "TRUE")
        step_max_len = 0 if full_transcript else 240
        active_conv_steps = 0
        wt_needles = _worktree_needles(worktree_path)
        owned_conv_key: str | None = None

        def _is_eligible_concurrent(conv_key: str, raw_text: str) -> bool:
            nonlocal owned_conv_key
            if conv_key == owned_conv_key:
                return True
            if conv_key in pre_existing_convs:
                return False
            if not any(needle in raw_text for needle in wt_needles):
                return False
            with _CLAIMED_TRANSCRIPTS_LOCK:
                if conv_key in _CLAIMED_TRANSCRIPTS:
                    return False
                _CLAIMED_TRANSCRIPTS.add(conv_key)
                owned_conv_key = conv_key
                return True

        while proc.poll() is None:
            elapsed = time.monotonic() - start
            if elapsed >= timeout_seconds:
                timed_out = True
                _terminate_process_group(proc)
                break

            if stream_progress:
                for bdir in brain_dirs:
                    if not bdir.exists() or not bdir.is_dir():
                        continue
                    for child in bdir.iterdir():
                        if not child.is_dir():
                            continue
                        conv_key = str(child.resolve())
                        if brain_dir is None and not concurrent_mode and conv_key in pre_existing_convs:
                            continue
                        if concurrent_mode and brain_dir is None and owned_conv_key is not None and conv_key != owned_conv_key:
                            continue
                        tpath = _resolve_transcript_file(child)
                        if not tpath.exists():
                            continue
                        try:
                            if tpath.stat().st_mtime < wall_start - 1.0:
                                continue
                            raw_text = tpath.read_text(encoding="utf-8", errors="ignore")
                            if concurrent_mode and brain_dir is None:
                                if not _is_eligible_concurrent(conv_key, raw_text):
                                    continue
                            lines = raw_text.splitlines()
                            prev_idx = seen_counts.get(conv_key, 0)
                            if len(lines) > prev_idx:
                                active_conv_steps = len(lines)
                                for new_ln in lines[prev_idx:]:
                                    formatted = format_transcript_step_line(
                                        new_ln,
                                        conv_id=child.name,
                                        elapsed=elapsed,
                                        max_text_len=step_max_len,
                                    )
                                    if formatted:
                                        if not concurrent_mode:
                                            print(formatted, flush=True)
                                        if step_callback is not None:
                                            step_callback(formatted, elapsed, active_conv_steps)
                                seen_counts[conv_key] = len(lines)
                                last_heartbeat = time.monotonic()
                        except Exception:
                            pass

                if step_callback is not None and (elapsed - last_tick >= 1.0):
                    step_callback(None, elapsed, active_conv_steps)
                    last_tick = elapsed

                if not concurrent_mode and time.monotonic() - last_heartbeat >= 15.0:
                    hb_msg = f"  ↳ [{elapsed:5.1f}s] Agent running... (steps={active_conv_steps})"
                    print(hb_msg, flush=True)
                    last_heartbeat = time.monotonic()

            time.sleep(0.2)

        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)

        # Post-exit final brain scan (runs regardless of stream_progress) to capture active transcript
        active_transcript_path: Path | None = None
        best_mtime = -1.0
        for bdir in brain_dirs:
            if not bdir.exists() or not bdir.is_dir():
                continue
            for child in bdir.iterdir():
                if not child.is_dir():
                    continue
                conv_key = str(child.resolve())
                if brain_dir is None and not concurrent_mode and conv_key in pre_existing_convs:
                    continue
                if concurrent_mode and brain_dir is None and owned_conv_key is not None and conv_key != owned_conv_key:
                    continue
                tpath = _resolve_transcript_file(child)
                if not tpath.exists():
                    continue
                try:
                    mtime = tpath.stat().st_mtime
                except OSError:
                    continue
                if mtime < wall_start - 1.0:
                    continue
                if concurrent_mode and brain_dir is None:
                    try:
                        raw_text = tpath.read_text(encoding="utf-8", errors="ignore")
                    except OSError:
                        continue
                    if not _is_eligible_concurrent(conv_key, raw_text):
                        continue
                if mtime > best_mtime:
                    best_mtime = mtime
                    active_transcript_path = tpath

        wall_clock = round(time.monotonic() - start, 2)
        return {
            "wall_clock_seconds": wall_clock,
            "timed_out": timed_out,
            "tool_exit_code": -1 if timed_out else (proc.returncode if proc.returncode is not None else 0),
            "stdout": "".join(stdout_chunks),
            "stderr": "".join(stderr_chunks),
            "transcript_path": str(active_transcript_path) if active_transcript_path else None,
        }


class AntigravityAdapter(BaseToolAdapter):
    """Headless CLI adapter for Google Antigravity (`agy`)."""

    uses_antigravity_brain: bool = True

    def build_command_and_env(
        self, prompt: str, model: str, extra_env: dict[str, str] | None = None
    ) -> tuple[list[str], dict[str, str]]:
        env = os.environ.copy()
        if extra_env:
            env.update(extra_env)
        cmd = [
            "agy",
            "-p",
            prompt,
            "--model",
            model,
            "--output-format",
            "json",
            "--dangerously-skip-permissions",
        ]
        return cmd, env


class ClaudeCodeAdapter(BaseToolAdapter):
    """Headless CLI adapter for Anthropic Claude Code (`claude`)."""

    def build_command_and_env(
        self, prompt: str, model: str, extra_env: dict[str, str] | None = None
    ) -> tuple[list[str], dict[str, str]]:
        env = os.environ.copy()
        env["ANTHROPIC_MODEL"] = model
        env["CLAUDE_MODEL"] = model
        if extra_env:
            env.update(extra_env)
        cmd = [
            "claude",
            "-p",
            prompt,
            "--model",
            model,
            "--output-format",
            "json",
            "--dangerously-skip-permissions",
        ]
        return cmd, env


class CodexAdapter(BaseToolAdapter):
    """Headless CLI adapter for OpenAI Codex CLI (`codex exec --json`)."""

    def build_command_and_env(
        self, prompt: str, model: str, extra_env: dict[str, str] | None = None
    ) -> tuple[list[str], dict[str, str]]:
        env = os.environ.copy()
        if extra_env:
            env.update(extra_env)
        cmd = [
            "codex",
            "exec",
            "--json",
            "--model",
            model,
            "--sandbox",
            "workspace-write",
            "--",
            prompt,
        ]
        return cmd, env


class CommandTemplateAdapter(BaseToolAdapter):
    """Configurable CLI adapter supporting safe token-level command templates or explicit argv lists."""

    def __init__(
        self,
        command_template: str | None = None,
        argv: tuple[str, ...] | list[str] | None = None,
    ) -> None:
        if (command_template is None) == (argv is None):
            raise ValueError("Provide exactly one of 'command_template' or 'argv'.")
        self.command_template = command_template
        self._tokens: list[str]
        if argv is not None:
            tokens = list(argv)
        else:
            assert command_template is not None
            try:
                tokens = shlex.split(command_template)
            except ValueError as exc:
                raise ValueError(f"Invalid command_template syntax: {exc}") from exc
        if not tokens or not isinstance(tokens[0], str) or not tokens[0].strip():
            raise ValueError("Adapter command must contain a non-empty executable token.")
        self._tokens = tokens

    def build_command_and_env(
        self, prompt: str, model: str, extra_env: dict[str, str] | None = None
    ) -> tuple[list[str], dict[str, str]]:
        env = os.environ.copy()
        env["BENCHMARK_MODEL"] = model
        env["BENCHMARK_PROMPT"] = prompt
        if extra_env:
            env.update(extra_env)

        def _subst(match: re.Match[str]) -> str:
            return model if match.group(0) == "{model}" else prompt

        cmd = [_PLACEHOLDER_RE.sub(_subst, tok) for tok in self._tokens]
        return cmd, env


def create_adapter(entry: MatrixEntry) -> BaseToolAdapter:
    """Factory returning the appropriate tool adapter for a MatrixEntry."""
    if entry.argv is not None:
        return CommandTemplateAdapter(argv=entry.argv)
    if entry.command_template is not None:
        return CommandTemplateAdapter(command_template=entry.command_template)
    tool_norm = entry.tool.lower().strip()
    if tool_norm in ("antigravity", "agy"):
        return AntigravityAdapter()
    if tool_norm in ("claude-code", "claude"):
        return ClaudeCodeAdapter()
    if tool_norm in ("codex", "codex-cli"):
        return CodexAdapter()
    raise ValueError(
        f"Unsupported tool '{entry.tool}'. Use 'antigravity', 'claude-code', 'codex', or provide 'command_template'/'argv'."
    )
