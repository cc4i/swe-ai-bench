"""Pure-stdlib Google Cloud Build controller, Secret Manager auth, and anti-contamination bundler."""

from __future__ import annotations

import base64
from dataclasses import replace
from datetime import datetime, timezone
import getpass
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import Any
import urllib.parse

from swe_ai_bench import __version__
from swe_ai_bench.cloud_schemas import (
    CANONICAL_HARNESSES,
    CLOUD_MACHINE_TYPES,
    CLOUD_REGION_RE,
    CREDENTIAL_ALLOWLISTED_REL_PATHS,
    CREDENTIAL_HARNESSES,
    CREDENTIAL_MODES,
    ENV_VAR_KEY_RE,
    SHARD_STATES,
    SUITE_LANGUAGES,
    TRIGGER_REASONS,
    CredentialEnvelope,
    CredentialFile,
    FinalizerManifest,
    SchemaValidationError,
    ShardManifest,
    ShardStatus,
    SuiteSummary,
    normalize_bucket_name,
    validate_cloud_bucket,
    validate_cloud_machine_type,
    validate_cloud_project,
    validate_cloud_secret,
    validate_dispatch_repo,
    validate_image_tag,
    validate_shard_id,
    validate_sweep_id,
)
from swe_ai_bench.miner import TaskLoader
from swe_ai_bench.models import (
    BenchmarkRunRecord,
    MatrixEntry,
    TaskSpec,
    normalize_canonical_harness,
)
from swe_ai_bench.report import (
    generate_reports,
    load_records_from_jsonl,
    load_task_catalog,
)
from swe_ai_bench.runner import BenchmarkOrchestrator
from swe_ai_bench.sandbox import _clean_git_env

DEFAULT_CLOUD_REGION = "us-central1"
DEFAULT_SECRET_PREFIX = "swe-ai-bench-auth-"
DEFAULT_DISPATCH_SECRET = "swe-ai-bench-gh-dispatch"
DEFAULT_CLOUD_MACHINE_TYPE = "E2_HIGHCPU_8"
DEFAULT_CLOUD_MAX_PARALLEL = 10
MAX_CLOUD_MAX_PARALLEL = 50
DEFAULT_POLL_INTERVAL_S = 15
DEFAULT_POLL_TIMEOUT_S = 7200
MAX_CREDENTIAL_FILE_RAW_BYTES = 49152

_DOT_GEMINI = ".gemini"
_DOT_CODEX = ".codex"
_AGY_SETTINGS_REL = "/".join((_DOT_GEMINI, "antigravity-cli", "settings.json"))

_DEFAULT_AUTH_ENV_VARS: dict[tuple[str, str], str] = {
    ("claude", "api-key"): "ANTHROPIC_API_KEY",
    ("claude", "oauth-token"): "CLAUDE_CODE_OAUTH_TOKEN",
    ("codex", "api-key"): "OPENAI_API_KEY",
    ("agy", "api-key"): "GEMINI_API_KEY",
}

_FORBIDDEN_CRED_ENV_KEYS: frozenset[str] = frozenset(
    {
        "SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON",
        "HOME",
        "CODEX_HOME",
        "IFS",
        "BASH_ENV",
        "ENV",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "DYLD_INSERT_LIBRARIES",
        "DYLD_LIBRARY_PATH",
    }
)

_TERMINAL_SHARD_STATES: frozenset[str] = frozenset({"COMPLETE", "FAILED", "TIMEOUT"})
_CB_TERMINAL_STATUSES: frozenset[str] = frozenset(
    {"SUCCESS", "FAILURE", "INTERNAL_ERROR", "TIMEOUT", "CANCELLED", "EXPIRED"}
)
_SAFE_SHARD_CHARS_RE = re.compile(r"[^A-Za-z0-9._:-]+")
_SAFE_REF_CHARS_RE = re.compile(r"[^A-Za-z0-9._-]+")
_IMAGE_URI_RE = re.compile(r"^[A-Za-z0-9._:/@-]{1,256}$")
_SHA256_RE = re.compile(r"^sha256:[a-f0-9]{64}$")
_SERVICE_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9._+-]+@[A-Za-z0-9.-]+$")


class CloudValidationError(ValueError):
    """Raised on invalid CLI arguments, schemas, paths, or pre-flight failures (exit 2)."""


class CloudRuntimeError(RuntimeError):
    """Raised on GCP runtime / gcloud execution failures (exit 1)."""


def default_cloud_registry(cloud_project: str, cloud_region: str = DEFAULT_CLOUD_REGION) -> str:
    proj = validate_cloud_project(cloud_project)
    reg = _validate_cloud_region(cloud_region)
    return f"{reg}-docker.pkg.dev/{proj}/swe-ai-bench"


def default_secret_name(harness: str, prefix: str = DEFAULT_SECRET_PREFIX) -> str:
    return validate_cloud_secret(f"{prefix}{harness}")


def _validate_cloud_region(region: str) -> str:
    if not isinstance(region, str) or not CLOUD_REGION_RE.fullmatch(region.strip()):
        raise CloudValidationError(f"Invalid --cloud-region: {region!r}")
    return region.strip()


def _validate_service_account(sa: str | None) -> str | None:
    if sa is None:
        return None
    cleaned = sa.strip()
    if not cleaned or not _SERVICE_ACCOUNT_RE.fullmatch(cleaned):
        raise CloudValidationError(f"Invalid --cloud-service-account: {sa!r}")
    return cleaned


def _validate_image_uri(image: str, ctx: str = "image") -> str:
    cleaned = image.strip()
    if not cleaned or len(cleaned) > 256 or not _IMAGE_URI_RE.fullmatch(cleaned) or ".." in cleaned:
        raise CloudValidationError(f"Invalid {ctx}: {image!r}")
    return cleaned


def _validate_suite_repo_url(repo_url: str) -> str:
    cleaned = repo_url.strip()
    if not cleaned or any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise CloudValidationError(f"Invalid suite repo_url: {repo_url!r}")
    parsed = urllib.parse.urlsplit(cleaned)
    if (
        parsed.scheme != "https"
        or parsed.hostname != "github.com"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port is not None
    ):
        raise CloudValidationError(
            f"Suite repo_url must use https://github.com/<owner>/<repo> without credentials (SEC-11): {repo_url!r}"
        )
    path_parts = [p for p in parsed.path.split("/") if p]
    if len(path_parts) < 2 or any(part in (".", "..") for part in path_parts) or parsed.query or parsed.fragment:
        raise CloudValidationError(f"Invalid suite repo_url path: {repo_url!r}")
    return cleaned


def _generate_sweep_id() -> str:
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    rand = secrets.token_hex(4)
    return validate_sweep_id(f"sweep-{ts}-{rand}")


def _run_gcloud(
    args: list[str],
    *,
    input_text: str | None = None,
    cwd: Path | None = None,
    timeout: int = 600,
) -> subprocess.CompletedProcess[str]:
    cmd = list(args) if (args and args[0] == "gcloud") else ["gcloud", *args]
    try:
        return subprocess.run(
            cmd,
            input=input_text,
            cwd=cwd,
            capture_output=True,
            text=True,
            shell=False,
            check=False,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise CloudRuntimeError(
            "gcloud CLI not found on PATH; install Google Cloud SDK to use Cloud Build commands."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise CloudRuntimeError(f"gcloud command timed out after {timeout}s: {' '.join(cmd[:4])}") from exc


def _resolve_cloud_build_sa(cloud_project: str, explicit_sa: str | None = None) -> str:
    validated_explicit = _validate_service_account(explicit_sa)
    if validated_explicit is not None:
        return validated_explicit
    res = _run_gcloud(
        ["gcloud", "projects", "describe", cloud_project, "--format=value(projectNumber)"],
        timeout=60,
    )
    if res.returncode != 0:
        raise CloudRuntimeError(
            f"Failed to resolve projectNumber for '{cloud_project}' via gcloud projects describe: "
            f"{res.stderr.strip()}"
        )
    proj_num = res.stdout.strip()
    if not proj_num or not proj_num.isdigit():
        raise CloudRuntimeError(
            f"Unexpected projectNumber output for '{cloud_project}': {proj_num!r}"
        )
    return f"{proj_num}@cloudbuild.gserviceaccount.com"


def _policy_has_binding(policy_json: str, member: str, role: str) -> bool:
    try:
        payload = json.loads(policy_json) if policy_json.strip() else {}
    except json.JSONDecodeError:
        return False
    if not isinstance(payload, dict):
        return False
    bindings = payload.get("bindings", [])
    if not isinstance(bindings, list):
        return False
    for binding in bindings:
        if not isinstance(binding, dict):
            continue
        if binding.get("role") != role:
            continue
        members = binding.get("members", [])
        if isinstance(members, list) and member in members:
            return True
    return False


def _normalize_auth_harness(raw_harness: str) -> str:
    raw = raw_harness.strip().lower()
    if raw == "custom":
        return "custom"
    norm = normalize_canonical_harness(raw)
    if norm == "custom":
        raise CloudValidationError(
            f"Unsupported harness {raw_harness!r}; expected one of claude, codex, agy, custom."
        )
    return norm


def _read_regular_non_symlink_bytes(path_obj: Path, *, max_bytes: int | None = None) -> bytes:
    if not os.path.lexists(path_obj):
        raise CloudValidationError(f"Credential file does not exist: {path_obj}")
    if os.path.islink(path_obj):
        raise CloudValidationError(f"Refusing symlink credential path: {path_obj}")
    st = os.lstat(path_obj)
    if not stat.S_ISREG(st.st_mode):
        raise CloudValidationError(f"Credential path is not a regular file: {path_obj}")
    if max_bytes is not None and st.st_size > max_bytes:
        raise CloudValidationError(
            f"Credential file {path_obj} exceeds maximum size ({max_bytes} bytes)."
        )
    data = path_obj.read_bytes()
    if max_bytes is not None and len(data) > max_bytes:
        raise CloudValidationError(
            f"Credential file {path_obj} exceeds maximum size ({max_bytes} bytes)."
        )
    return data


def _resolve_auth_bundle_rel_path(file_path: Path, harness: str) -> str:
    allowed_prefix = _DOT_CODEX if harness == "codex" else _DOT_GEMINI
    candidates = sorted(
        (rel for rel in CREDENTIAL_ALLOWLISTED_REL_PATHS if rel.startswith(allowed_prefix)),
        key=len,
        reverse=True,
    )
    posix_str = file_path.as_posix()
    for rel in candidates:
        if posix_str == rel or posix_str.endswith("/" + rel):
            return rel
    name_matches = [rel for rel in candidates if Path(rel).name == file_path.name]
    if len(name_matches) == 1:
        return name_matches[0]
    raise CloudValidationError(
        f"File {file_path} does not match any allowlisted {harness} credential path."
    )


def _collect_home_auth_files(harness: str) -> list[CredentialFile]:
    home_env = os.environ.get("HOME", "").strip()
    home_dir = Path(home_env) if home_env else Path.home()
    codex_home_env = os.environ.get("CODEX_HOME", "").strip()
    codex_root = Path(codex_home_env) if codex_home_env else None

    allowed_prefix = _DOT_CODEX if harness == "codex" else _DOT_GEMINI
    rel_candidates = sorted(
        rel for rel in CREDENTIAL_ALLOWLISTED_REL_PATHS if rel.startswith(allowed_prefix)
    )

    collected: list[CredentialFile] = []
    seen_rels: set[str] = set()
    for rel in rel_candidates:
        if harness == "codex" and codex_root is not None and rel.startswith(_DOT_CODEX + "/"):
            candidate = codex_root / rel.split("/", 1)[1]
            root_for_walk = codex_root
            walk_parts = tuple(rel.split("/")[1:])
        else:
            candidate = home_dir / rel
            root_for_walk = home_dir
            walk_parts = tuple(rel.split("/"))

        if not os.path.lexists(candidate):
            continue
        cur = root_for_walk
        for part in walk_parts[:-1]:
            cur = cur / part
            if os.path.islink(cur):
                raise CloudValidationError(f"Refusing symlink directory in credential path: {cur}")
        raw_bytes = _read_regular_non_symlink_bytes(
            candidate, max_bytes=MAX_CREDENTIAL_FILE_RAW_BYTES
        )
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        collected.append(CredentialFile(rel_path=rel, content_b64=b64, mode_octal="0600"))
        seen_rels.add(rel)

    if not collected:
        raise CloudValidationError(
            f"No allowlisted {harness} auth files found under {home_dir}."
        )
    return collected


def _parse_kv_or_json_env_payload(raw_text: str, ctx: str) -> dict[str, str]:
    stripped = raw_text.strip()
    if not stripped:
        raise CloudValidationError(f"{ctx} is empty.")
    if stripped.startswith("{"):
        try:
            loaded = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise CloudValidationError(f"{ctx} contains invalid JSON.") from exc
        if not isinstance(loaded, dict) or not loaded:
            raise CloudValidationError(f"{ctx} JSON must be a non-empty object.")
        out: dict[str, str] = {}
        for k, v in loaded.items():
            if not isinstance(k, str) or not isinstance(v, str) or not v:
                raise CloudValidationError(f"{ctx} values must be non-empty strings.")
            out[k] = v
        return out

    parsed: dict[str, str] = {}
    for line in stripped.splitlines():
        line_s = line.strip()
        if not line_s or line_s.startswith("#"):
            continue
        if line_s.startswith("export "):
            line_s = line_s[7:].strip()
        if "=" not in line_s:
            raise CloudValidationError(f"{ctx} contains malformed KEY=VALUE line.")
        k, v = line_s.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and ((v[0] == '"' and v[-1] == '"') or (v[0] == "'" and v[-1] == "'")):
            v = v[1:-1]
        if not k or not v:
            raise CloudValidationError(f"{ctx} contains empty key or value.")
        parsed[k] = v
    if not parsed:
        raise CloudValidationError(f"{ctx} contained no environment variables.")
    return parsed


def _build_credential_envelope(
    *,
    harness: str,
    mode: str,
    cloud_project: str,
    from_env: list[str],
    from_file: list[Path],
    from_home: bool,
    use_stdin: bool,
    vertex_region: str,
) -> CredentialEnvelope:
    if mode not in CREDENTIAL_MODES:
        raise CloudValidationError(
            f"Unsupported --mode {mode!r}; expected one of {sorted(CREDENTIAL_MODES)}."
        )
    if harness not in CREDENTIAL_HARNESSES:
        raise CloudValidationError(
            f"Unsupported harness {harness!r}; expected one of {sorted(CREDENTIAL_HARNESSES)}."
        )

    if mode == "vertex-adc":
        if harness not in {"claude", "agy"}:
            raise CloudValidationError("--mode vertex-adc is supported for 'claude' or 'agy' only.")
        if from_env or from_file or from_home or use_stdin:
            raise CloudValidationError(
                "--mode vertex-adc does not accept --from-env, --from-file, --from-home, or --stdin."
            )
        region_val = (vertex_region or "global").strip() or "global"
        if harness == "claude":
            return CredentialEnvelope.from_dict(
                {
                    "schema_version": "1",
                    "harness": "claude",
                    "mode": "vertex-adc",
                    "env_vars": {
                        "CLAUDE_CODE_USE_VERTEX": "1",
                        "ANTHROPIC_VERTEX_PROJECT_ID": cloud_project,
                        "CLOUD_ML_REGION": region_val,
                    },
                    "files": [],
                }
            )
        settings_payload = (json.dumps({"gcp": {"project": cloud_project, "location": region_val}}) + "\n").encode("utf-8")
        return CredentialEnvelope.from_dict(
            {
                "schema_version": "1",
                "harness": "agy",
                "mode": "vertex-adc",
                "env_vars": {
                    "AGY_ADC_AUTH": "1",
                    "GOOGLE_CLOUD_PROJECT": cloud_project,
                    "GOOGLE_CLOUD_LOCATION": region_val,
                },
                "files": [
                    {
                        "rel_path": _AGY_SETTINGS_REL,
                        "content_b64": base64.b64encode(settings_payload).decode("ascii"),
                        "mode_octal": "0600",
                    }
                ],
            }
        )

    if mode == "auth-bundle":
        if harness not in {"codex", "agy"}:
            raise CloudValidationError("--mode auth-bundle is supported for 'codex' or 'agy' only.")
        if from_env or use_stdin:
            raise CloudValidationError(
                "--mode auth-bundle accepts only --from-file or --from-home."
            )
        if not from_file and not from_home:
            raise CloudValidationError(
                "--mode auth-bundle requires at least one --from-file or --from-home."
            )
        files_by_rel: dict[str, CredentialFile] = {}
        if from_home:
            for item in _collect_home_auth_files(harness):
                files_by_rel[item.rel_path] = item
        for p in from_file:
            raw_bytes = _read_regular_non_symlink_bytes(p, max_bytes=MAX_CREDENTIAL_FILE_RAW_BYTES)
            rel = _resolve_auth_bundle_rel_path(p, harness)
            b64 = base64.b64encode(raw_bytes).decode("ascii")
            files_by_rel[rel] = CredentialFile(rel_path=rel, content_b64=b64, mode_octal="0600")
        if len(files_by_rel) > 8:
            raise CloudValidationError("auth-bundle exceeds maximum of 8 credential files.")
        return CredentialEnvelope.from_dict(
            {
                "schema_version": "1",
                "harness": harness,
                "mode": "auth-bundle",
                "env_vars": {},
                "files": [
                    {
                        "rel_path": cf.rel_path,
                        "content_b64": cf.content_b64,
                        "mode_octal": cf.mode_octal,
                    }
                    for cf in files_by_rel.values()
                ],
            }
        )

    if mode == "litellm":
        if harness != "claude":
            raise CloudValidationError("--mode litellm is supported for 'claude' only.")
        if from_home:
            raise CloudValidationError("--mode litellm does not support --from-home.")
        if (1 if from_env else 0) + (1 if from_file else 0) + (1 if use_stdin else 0) > 1:
            raise CloudValidationError(
                "Specify only one source kind among --from-env, --from-file, or --stdin for litellm mode."
            )
        env_vars: dict[str, str] = {}
        if from_env:
            for var_name in from_env:
                if not ENV_VAR_KEY_RE.fullmatch(var_name) or var_name in _FORBIDDEN_CRED_ENV_KEYS:
                    raise CloudValidationError(f"Invalid environment variable name: {var_name!r}")
                val = os.environ.get(var_name, "").strip()
                if not val:
                    raise CloudValidationError(
                        f"Environment variable {var_name!r} is unset or empty."
                    )
                env_vars[var_name] = val
        elif from_file:
            if len(from_file) != 1:
                raise CloudValidationError("--mode litellm accepts a single --from-file JSON/env file.")
            raw_text = _read_regular_non_symlink_bytes(from_file[0], max_bytes=65536).decode("utf-8")
            env_vars = _parse_kv_or_json_env_payload(raw_text, str(from_file[0]))
        elif use_stdin:
            env_vars = _parse_kv_or_json_env_payload(sys.stdin.read(), "stdin")
        else:
            if not sys.stdin.isatty():
                raise CloudValidationError(
                    "Non-interactive litellm auth set requires --from-env, --from-file, or --stdin."
                )
            prompted = getpass.getpass("Enter GEMINI_API_KEY (or provider API key) for LiteLLM: ").strip()
            if not prompted:
                raise CloudValidationError("Empty credential provided.")
            env_vars["GEMINI_API_KEY"] = prompted

        for k in env_vars:
            if not ENV_VAR_KEY_RE.fullmatch(k) or k in _FORBIDDEN_CRED_ENV_KEYS:
                raise CloudValidationError(f"Invalid or reserved env var key: {k!r}")
        return CredentialEnvelope.from_dict(
            {
                "schema_version": "1",
                "harness": "claude",
                "mode": "litellm",
                "env_vars": env_vars,
                "files": [],
            }
        )

    # api-key or oauth-token
    if mode == "oauth-token" and harness != "claude":
        raise CloudValidationError("--mode oauth-token is supported for 'claude' only.")
    if from_home:
        raise CloudValidationError(f"--mode {mode} does not support --from-home.")
    source_count = (1 if from_env else 0) + (1 if from_file else 0) + (1 if use_stdin else 0)
    if source_count > 1:
        raise CloudValidationError(
            "Specify at most one credential source among --from-env, --from-file, or --stdin."
        )
    if len(from_env) > 1 or len(from_file) > 1:
        raise CloudValidationError(f"--mode {mode} accepts at most one --from-env or --from-file.")

    secret_val = ""
    source_env_name: str | None = None
    if from_env:
        source_env_name = from_env[0]
        if not ENV_VAR_KEY_RE.fullmatch(source_env_name):
            raise CloudValidationError(f"Invalid --from-env variable name: {source_env_name!r}")
        secret_val = os.environ.get(source_env_name, "").strip()
        if not secret_val:
            raise CloudValidationError(
                f"Environment variable {source_env_name!r} is unset or empty."
            )
    elif from_file:
        try:
            secret_val = _read_regular_non_symlink_bytes(from_file[0], max_bytes=16384).decode("utf-8").strip()
        except UnicodeDecodeError as exc:
            raise CloudValidationError(f"Credential file {from_file[0]} must be valid UTF-8.") from exc
    elif use_stdin:
        secret_val = sys.stdin.read().strip()
    else:
        if not sys.stdin.isatty():
            raise CloudValidationError(
                f"Non-interactive auth set requires --from-env, --from-file, or --stdin for {harness}:{mode}."
            )
        target_var = _DEFAULT_AUTH_ENV_VARS.get((harness, mode), "API_KEY")
        secret_val = getpass.getpass(f"Enter {target_var} for {harness} ({mode}): ").strip()

    if not secret_val:
        raise CloudValidationError("Credential value must not be empty.")

    target_env_key = _DEFAULT_AUTH_ENV_VARS.get((harness, mode))
    if target_env_key is None:
        target_env_key = source_env_name or "CUSTOM_API_KEY"
    if target_env_key in _FORBIDDEN_CRED_ENV_KEYS or not ENV_VAR_KEY_RE.fullmatch(target_env_key):
        raise CloudValidationError(f"Invalid target environment variable: {target_env_key!r}")

    files_list: list[dict[str, str]] = []
    if harness == "agy" and mode == "api-key":
        settings_b64 = base64.b64encode(b'{"modelProvider": "gemini"}\n').decode("ascii")
        files_list.append(
            {
                "rel_path": _AGY_SETTINGS_REL,
                "content_b64": settings_b64,
                "mode_octal": "0600",
            }
        )

    return CredentialEnvelope.from_dict(
        {
            "schema_version": "1",
            "harness": harness,
            "mode": mode,
            "env_vars": {target_env_key: secret_val},
            "files": files_list,
        }
    )


def cloud_auth_set(
    *,
    harness: str,
    mode: str,
    cloud_project: str,
    from_env: list[str] | None = None,
    from_file: list[Path] | None = None,
    from_home: bool = False,
    use_stdin: bool = False,
    vertex_region: str = "global",
    cloud_service_account: str | None = None,
    secret_name: str | None = None,
) -> int:
    proj = validate_cloud_project(cloud_project)
    norm_harness = _normalize_auth_harness(harness)
    resolved_secret = (
        validate_cloud_secret(secret_name)
        if secret_name is not None
        else default_secret_name(norm_harness)
    )
    envelope = _build_credential_envelope(
        harness=norm_harness,
        mode=mode,
        cloud_project=proj,
        from_env=list(from_env or []),
        from_file=list(from_file or []),
        from_home=bool(from_home),
        use_stdin=bool(use_stdin),
        vertex_region=vertex_region,
    )
    sa = _resolve_cloud_build_sa(proj, cloud_service_account)

    desc = _run_gcloud(
        ["gcloud", "secrets", "describe", resolved_secret, "--project", proj, "--format=json"],
        timeout=60,
    )
    if desc.returncode != 0:
        created = _run_gcloud(
            [
                "gcloud",
                "secrets",
                "create",
                resolved_secret,
                "--project",
                proj,
                "--replication-policy=automatic",
            ],
            timeout=60,
        )
        if created.returncode != 0:
            raise CloudRuntimeError(
                f"Failed to create Secret Manager secret '{resolved_secret}': {created.stderr.strip()}"
            )

    added = _run_gcloud(
        [
            "gcloud",
            "secrets",
            "versions",
            "add",
            resolved_secret,
            "--project",
            proj,
            "--data-file=-",
        ],
        input_text=envelope.to_json(),
        timeout=60,
    )
    if added.returncode != 0:
        raise CloudRuntimeError(
            f"Failed to add secret version to '{resolved_secret}': {added.stderr.strip()}"
        )

    iam_res = _run_gcloud(
        [
            "gcloud",
            "secrets",
            "add-iam-policy-binding",
            resolved_secret,
            "--project",
            proj,
            f"--member=serviceAccount:{sa}",
            "--role=roles/secretmanager.secretAccessor",
            "--quiet",
        ],
        timeout=60,
    )
    if iam_res.returncode != 0:
        raise CloudRuntimeError(
            f"Failed to grant roles/secretmanager.secretAccessor on '{resolved_secret}' to {sa}: "
            f"{iam_res.stderr.strip()}"
        )

    print(
        f"Stored {norm_harness} ({mode}) credentials in Secret Manager secret '{resolved_secret}' "
        f"(project={proj}, cloud_build_sa={sa})."
    )
    if norm_harness == "agy" and mode == "auth-bundle" and from_home and sys.platform == "darwin":
        print(
            "Warning: on macOS, 'agy login' stores OAuth tokens in macOS Keychain, which cannot be exported to Linux Cloud Build containers. "
            f"For headless Cloud Build runs, prefer: swe-ai-bench cloud auth set agy --mode vertex-adc --vertex-region global --cloud-project {proj} "
            f"(or --mode api-key --from-env GEMINI_API_KEY --cloud-project {proj}, or bundle auth files created on Linux).",
            file=sys.stderr,
        )
    return 0


def _missing_secret_remediation(secret_name: str, remediation_harness: str, cloud_project: str) -> str:
    if secret_name == DEFAULT_DISPATCH_SECRET:
        return (
            f"Run: gcloud secrets create {DEFAULT_DISPATCH_SECRET} --project {cloud_project} "
            f"--replication-policy=automatic && printf '%s' \"$GH_DISPATCH_TOKEN\" | "
            f"gcloud secrets versions add {DEFAULT_DISPATCH_SECRET} --data-file=- --project {cloud_project}"
        )
    return f"Run: swe-ai-bench cloud auth set {remediation_harness} --mode api-key --cloud-project {cloud_project}"


def _verify_single_secret_ready(
    *,
    cloud_project: str,
    secret_name: str,
    sa: str,
    remediation_harness: str,
    project_policy_cache: list[str | None] | None = None,
) -> tuple[bool, str]:
    desc = _run_gcloud(
        ["gcloud", "secrets", "describe", secret_name, "--project", cloud_project, "--format=json"],
        timeout=60,
    )
    if desc.returncode != 0:
        return (
            False,
            f"Secret '{secret_name}' missing in project '{cloud_project}'. "
            + _missing_secret_remediation(secret_name, remediation_harness, cloud_project),
        )

    vers = _run_gcloud(
        [
            "gcloud",
            "secrets",
            "versions",
            "list",
            secret_name,
            "--project",
            cloud_project,
            "--filter=state=ENABLED",
            "--limit=1",
            "--format=json",
        ],
        timeout=60,
    )
    if vers.returncode != 0:
        return (False, f"Failed to list versions for '{secret_name}': {vers.stderr.strip()}")
    try:
        vers_list = json.loads(vers.stdout or "[]")
    except json.JSONDecodeError:
        vers_list = []
    if not isinstance(vers_list, list) or len(vers_list) == 0:
        return (
            False,
            f"Secret '{secret_name}' has no ENABLED version. "
            + _missing_secret_remediation(secret_name, remediation_harness, cloud_project),
        )

    member = f"serviceAccount:{sa}"
    sec_iam = _run_gcloud(
        ["gcloud", "secrets", "get-iam-policy", secret_name, "--project", cloud_project, "--format=json"],
        timeout=60,
    )
    has_accessor = sec_iam.returncode == 0 and _policy_has_binding(
        sec_iam.stdout, member, "roles/secretmanager.secretAccessor"
    )
    if not has_accessor:
        if project_policy_cache is not None and project_policy_cache[0] is not None:
            proj_policy = project_policy_cache[0]
        else:
            proj_iam = _run_gcloud(
                ["gcloud", "projects", "get-iam-policy", cloud_project, "--format=json"],
                timeout=60,
            )
            proj_policy = proj_iam.stdout if proj_iam.returncode == 0 else ""
            if project_policy_cache is not None:
                project_policy_cache[0] = proj_policy
        has_accessor = _policy_has_binding(
            proj_policy, member, "roles/secretmanager.secretAccessor"
        )
    if not has_accessor:
        return (
            False,
            f"Cloud Build SA '{sa}' lacks roles/secretmanager.secretAccessor on '{secret_name}'.",
        )

    # Validate envelope JSON & check vertex-adc IAM if relevant (skip non-envelope secrets like gh-dispatch)
    if secret_name != DEFAULT_DISPATCH_SECRET:
        acc = _run_gcloud(
            [
                "gcloud",
                "secrets",
                "versions",
                "access",
                "latest",
                f"--secret={secret_name}",
                "--project",
                cloud_project,
            ],
            timeout=60,
        )
        if acc.returncode != 0:
            return (False, f"Unable to access latest version of '{secret_name}'.")
        try:
            envelope = CredentialEnvelope.from_json(acc.stdout)
        except SchemaValidationError as exc:
            return (False, f"Secret '{secret_name}' payload failed CredentialEnvelope validation: {exc}")

        if envelope.mode == "vertex-adc":
            if project_policy_cache is not None and project_policy_cache[0] is not None:
                proj_policy = project_policy_cache[0]
            else:
                proj_iam = _run_gcloud(
                    ["gcloud", "projects", "get-iam-policy", cloud_project, "--format=json"],
                    timeout=60,
                )
                if proj_iam.returncode != 0:
                    return (
                        False,
                        f"Failed to check project IAM policy for roles/aiplatform.user: {proj_iam.stderr.strip()}",
                    )
                proj_policy = proj_iam.stdout
                if project_policy_cache is not None:
                    project_policy_cache[0] = proj_policy
            if not (
                _policy_has_binding(proj_policy, member, "roles/aiplatform.user")
                or _policy_has_binding(proj_policy, member, "roles/aiplatform.admin")
            ):
                return (
                    False,
                    f"Cloud Build SA '{sa}' lacks roles/aiplatform.user in project '{cloud_project}' for vertex-adc mode.",
                )

    return (True, f"OK: {secret_name} ready for {sa}")


def cloud_auth_check(
    *,
    harness: str = "all",
    cloud_project: str,
    cloud_service_account: str | None = None,
    secret_prefix: str = DEFAULT_SECRET_PREFIX,
    secret_name: str | None = None,
) -> int:
    proj = validate_cloud_project(cloud_project)
    raw_h = harness.strip().lower()
    if raw_h == "all":
        if secret_name is not None:
            raise CloudValidationError("--secret-name cannot be used with --harness all.")
        targets = ("claude", "codex", "agy")
    else:
        targets = (_normalize_auth_harness(raw_h),)

    sa = _resolve_cloud_build_sa(proj, cloud_service_account)
    policy_cache: list[str | None] = [None]
    all_ok = True
    for h in targets:
        sec = validate_cloud_secret(secret_name) if secret_name else default_secret_name(h, secret_prefix)
        ok, msg = _verify_single_secret_ready(
            cloud_project=proj,
            secret_name=sec,
            sa=sa,
            remediation_harness=h,
            project_policy_cache=policy_cache,
        )
        if ok:
            print(msg)
        else:
            all_ok = False
            print(f"FAIL: {msg}", file=sys.stderr)
    return 0 if all_ok else 1


def cloud_auth_revoke(
    *,
    harness: str,
    cloud_project: str,
    secret_name: str | None = None,
) -> int:
    proj = validate_cloud_project(cloud_project)
    norm_harness = _normalize_auth_harness(harness)
    sec = validate_cloud_secret(secret_name) if secret_name else default_secret_name(norm_harness)

    listed = _run_gcloud(
        [
            "gcloud",
            "secrets",
            "versions",
            "list",
            sec,
            "--project",
            proj,
            "--filter=state!=DESTROYED",
            "--format=value(name.basename())",
        ],
        timeout=60,
    )
    if listed.returncode != 0:
        raise CloudRuntimeError(
            f"Failed to list versions for secret '{sec}': {listed.stderr.strip()}"
        )
    versions = [ln.strip() for ln in listed.stdout.splitlines() if ln.strip()]
    revoked_count = 0
    for ver in versions:
        ver_id = ver.rsplit("/", 1)[-1]
        if not ver_id.isdigit():
            raise CloudRuntimeError(
                f"Unexpected Secret Manager version identifier for '{sec}': {ver!r}"
            )
        des = _run_gcloud(
            [
                "gcloud",
                "secrets",
                "versions",
                "destroy",
                ver_id,
                f"--secret={sec}",
                "--project",
                proj,
                "--quiet",
            ],
            timeout=60,
        )
        if des.returncode != 0:
            raise CloudRuntimeError(
                f"Failed to destroy version {ver_id} of secret '{sec}': {des.stderr.strip()}"
            )
        revoked_count += 1
    print(f"Revoked {revoked_count} version(s) of Secret Manager secret '{sec}' (project={proj}).")
    return 0


def _git_exec(
    repo_path: Path,
    args: list[str],
    *,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    env = _clean_git_env()
    res = subprocess.run(
        ["git", *args],
        cwd=repo_path,
        env=env,
        capture_output=True,
        text=True,
        shell=False,
        check=False,
    )
    if check and res.returncode != 0:
        raise CloudRuntimeError(
            f"git {' '.join(args[:3])} failed (exit {res.returncode}): {res.stderr.strip()}"
        )
    return res


def build_truncated_git_bundle(
    repo_path: Path,
    tasks: list[TaskSpec],
    output_bundle_path: Path,
) -> Path:
    """Create a future-truncated git bundle over task base_commits and ancestor tags only."""
    repo_resolved = repo_path.resolve()
    if not repo_resolved.is_dir():
        raise CloudValidationError(f"Target repository directory does not exist: {repo_path}")
    if not tasks:
        raise CloudValidationError("Cannot build repo bundle for an empty task list.")

    rev_check = _git_exec(repo_resolved, ["rev-parse", "--is-inside-work-tree"], check=False)
    if rev_check.returncode != 0:
        raise CloudValidationError(f"Path is not a git repository: {repo_path}")

    unique_commits: list[str] = []
    seen_commits: set[str] = set()
    ref_to_commit: list[tuple[str, str]] = []
    used_refs: set[str] = set()

    for idx, task in enumerate(tasks):
        sha = task.base_commit.strip()
        if not sha:
            raise CloudValidationError(f"Task '{task.task_id}' has empty base_commit.")
        verified = _git_exec(
            repo_resolved, ["rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}"], check=False
        )
        if verified.returncode != 0:
            raise CloudValidationError(
                f"Task '{task.task_id}' base_commit {sha!r} not found in {repo_path}."
            )
        full_sha = verified.stdout.strip()
        if full_sha not in seen_commits:
            seen_commits.add(full_sha)
            unique_commits.append(full_sha)

        safe_tid = _SAFE_REF_CHARS_RE.sub("_", task.task_id).strip(".") or f"task-{idx}"
        safe_tid = safe_tid.replace("..", "_")
        if safe_tid.endswith(".lock"):
            safe_tid = safe_tid[:-5] + "_lock"
        ref_name = f"refs/swe-ai-bench/base/{safe_tid}"
        if ref_name in used_refs:
            ref_name = f"{ref_name}_{idx}"
        used_refs.add(ref_name)
        ref_to_commit.append((ref_name, full_sha))

    created_refs: list[str] = []
    try:
        for ref_name, full_sha in ref_to_commit:
            _git_exec(repo_resolved, ["update-ref", ref_name, full_sha])
            created_refs.append(ref_name)

        tags_res = _git_exec(repo_resolved, ["for-each-ref", "--format=%(refname)", "refs/tags/"])
        included_tags: list[str] = []
        for tag_ref in tags_res.stdout.splitlines():
            tag_ref = tag_ref.strip()
            if not tag_ref:
                continue
            tag_commit = _git_exec(
                repo_resolved, ["rev-parse", "--verify", "--quiet", f"{tag_ref}^{{commit}}"], check=False
            )
            if tag_commit.returncode != 0:
                continue
            tag_sha = tag_commit.stdout.strip()
            is_ancestor = False
            for base_sha in unique_commits:
                anc = _git_exec(
                    repo_resolved,
                    ["merge-base", "--is-ancestor", tag_sha, base_sha],
                    check=False,
                )
                if anc.returncode == 0:
                    is_ancestor = True
                    break
            if is_ancestor:
                included_tags.append(tag_ref)

        output_bundle_path.parent.mkdir(parents=True, exist_ok=True)
        bundle_refs = [*created_refs, *included_tags]
        _git_exec(repo_resolved, ["bundle", "create", str(output_bundle_path), *bundle_refs])
        _git_exec(repo_resolved, ["bundle", "verify", str(output_bundle_path)])
    finally:
        for ref_name in reversed(created_refs):
            _git_exec(repo_resolved, ["update-ref", "-d", ref_name], check=False)

    return output_bundle_path


def _pack_tasks_tarball(tasks_dir: Path, tasks: list[TaskSpec], out_tar_path: Path) -> Path:
    tasks_root = tasks_dir.resolve()
    out_tar_path.parent.mkdir(parents=True, exist_ok=True)
    selected_ids = {t.task_id for t in tasks}
    with tarfile.open(out_tar_path, "w:gz") as tf:
        for entry in sorted(tasks_root.iterdir()):
            if entry.is_dir() and entry.name in selected_ids:
                tf.add(entry, arcname=entry.name, recursive=True)
    return out_tar_path


def _strip_image_tag(image_ref: str) -> str:
    if "@" in image_ref:
        return image_ref.split("@", 1)[0]
    if "/" in image_ref:
        prefix, leaf = image_ref.rsplit("/", 1)
        if ":" in leaf:
            leaf = leaf.split(":", 1)[0]
        return f"{prefix}/{leaf}"
    if ":" in image_ref:
        return image_ref.split(":", 1)[0]
    return image_ref


def resolve_image_digest(image_ref: str) -> str:
    """Resolve an Artifact Registry image reference to an immutable @sha256:... digest."""
    cleaned = _validate_image_uri(image_ref, ctx="harness_image")
    if "@sha256:" in cleaned:
        _, digest = cleaned.split("@", 1)
        if not _SHA256_RE.fullmatch(digest):
            raise CloudValidationError(f"Invalid sha256 digest in image URI: {cleaned!r}")
        return cleaned

    res = _run_gcloud(
        ["gcloud", "artifacts", "docker", "images", "describe", cleaned, "--format=json"],
        timeout=60,
    )
    if res.returncode != 0:
        raise CloudRuntimeError(
            f"Failed to resolve image digest for '{cleaned}': {res.stderr.strip()}"
        )
    try:
        payload = json.loads(res.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise CloudRuntimeError(
            f"Invalid JSON from gcloud artifacts docker images describe for '{cleaned}'"
        ) from exc

    digest_val: str | None = None
    fq_digest: str | None = None
    if isinstance(payload, dict):
        img_summary = payload.get("image_summary")
        if isinstance(img_summary, dict):
            if isinstance(img_summary.get("fully_qualified_digest"), str):
                fq_digest = img_summary["fully_qualified_digest"].strip()
            if isinstance(img_summary.get("digest"), str):
                digest_val = img_summary["digest"].strip()
        if digest_val is None and isinstance(payload.get("digest"), str):
            digest_val = payload["digest"].strip()

    if fq_digest and "@sha256:" in fq_digest:
        return fq_digest
    if digest_val and _SHA256_RE.fullmatch(digest_val):
        return f"{_strip_image_tag(cleaned)}@{digest_val}"
    raise CloudRuntimeError(
        f"Could not extract sha256 digest from Artifact Registry response for '{cleaned}'."
    )


def _resolve_entry_image_ref(
    entry: MatrixEntry,
    *,
    cloud_registry: str,
    cloud_base_image: str | None,
    cloud_image_tag: str | None,
) -> tuple[str, str]:
    norm_harness = normalize_canonical_harness(entry.tool)
    if norm_harness == "custom":
        raw_img = entry.image or cloud_base_image
        if not raw_img:
            raise CloudValidationError(
                f"Custom matrix entry '{entry.config_id}' (tool={entry.tool!r}) requires "
                "MatrixEntry.image or --cloud-base-image."
            )
        return norm_harness, _validate_image_uri(raw_img, ctx=f"image for {entry.config_id}")

    if entry.image:
        return norm_harness, _validate_image_uri(entry.image, ctx=f"image for {entry.config_id}")
    if cloud_base_image:
        return norm_harness, _validate_image_uri(cloud_base_image, ctx="--cloud-base-image")
    tag = validate_image_tag(cloud_image_tag) if cloud_image_tag else "latest"
    return norm_harness, f"{cloud_registry}/harness-{norm_harness}:{tag}"


def _format_yaml_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(str(value))


def _dump_yaml_value(value: Any, indent: int = 0) -> list[str]:
    pad = " " * indent
    if isinstance(value, dict):
        lines: list[str] = []
        for k, v in value.items():
            if isinstance(v, dict) and v:
                lines.append(f"{pad}{k}:")
                lines.extend(_dump_yaml_value(v, indent + 2))
            elif isinstance(v, list) and v:
                lines.append(f"{pad}{k}:")
                lines.extend(_dump_yaml_value(v, indent + 2))
            elif isinstance(v, dict):
                lines.append(f"{pad}{k}: {{}}")
            elif isinstance(v, list):
                lines.append(f"{pad}{k}: []")
            else:
                lines.append(f"{pad}{k}: {_format_yaml_scalar(v)}")
        return lines
    if isinstance(value, list):
        lines = []
        for item in value:
            if isinstance(item, dict):
                sub = _dump_yaml_value(item, indent + 2)
                if not sub:
                    lines.append(f"{pad}- {{}}")
                else:
                    first = sub[0].lstrip()
                    lines.append(f"{pad}- {first}")
                    lines.extend(sub[1:])
            elif isinstance(item, list):
                lines.append(f"{pad}-")
                lines.extend(_dump_yaml_value(item, indent + 2))
            else:
                lines.append(f"{pad}- {_format_yaml_scalar(item)}")
        return lines
    return [f"{pad}{_format_yaml_scalar(value)}"]


def render_cloudbuild_yaml(config: dict[str, Any]) -> str:
    """Render a Cloud Build config dictionary into clean YAML (pure stdlib)."""
    return "\n".join(_dump_yaml_value(config)) + "\n"


def build_worker_cloudbuild_config(
    *,
    cloud_project: str,
    gcs_bucket: str,
    gcs_prefix: str,
    sweep_id: str,
    shard_id: str,
    harness: str,
    harness_image: str,
    machine_type: str = DEFAULT_CLOUD_MACHINE_TYPE,
    secret_name: str | None = None,
    cloud_service_account: str | None = None,
    test_cmd: list[str] | None = None,
    lint_cmd: list[str] | None = None,
    sandbox_isolation: str = "hooks",
    isolate_global_config: bool = True,
    timeout_s: int = 7200,
) -> dict[str, Any]:
    """Build a least-privilege Cloud Build worker payload binding strictly <=1 harness secret."""
    proj = validate_cloud_project(cloud_project)
    bkt = normalize_bucket_name(gcs_bucket)
    swp = validate_sweep_id(sweep_id)
    shd = validate_shard_id(shard_id)
    mtype = validate_cloud_machine_type(machine_type)
    validated_sa = _validate_service_account(cloud_service_account)

    worker_args: list[str] = [
        "python3",
        "-m",
        "swe_ai_bench.cloud_worker",
        "--bucket",
        bkt,
        "--prefix",
        gcs_prefix,
        "--sweep-id",
        swp,
        "--shard-id",
        shd,
    ]
    if test_cmd:
        worker_args.extend(["--test-cmd", " ".join(shlex.quote(tok) for tok in test_cmd)])
    if lint_cmd:
        worker_args.extend(["--lint-cmd", " ".join(shlex.quote(tok) for tok in lint_cmd)])
    if sandbox_isolation:
        worker_args.extend(["--sandbox-isolation", sandbox_isolation])
    if isolate_global_config:
        worker_args.append("--isolate-global-config")

    step: dict[str, Any] = {
        "name": harness_image,
        "args": worker_args,
        "env": [
            "CLOUD_BUILD_ID=$BUILD_ID",
            f"SWE_AI_BENCH_HARNESS={harness}",
        ],
    }

    bounded_timeout = max(300, min(86400, int(timeout_s)))
    payload: dict[str, Any] = {
        "steps": [step],
        "options": {
            "machineType": mtype,
            "logging": "CLOUD_LOGGING_ONLY",
        },
        "timeout": f"{bounded_timeout}s",
    }
    if validated_sa is not None:
        payload["serviceAccount"] = f"projects/{proj}/serviceAccounts/{validated_sa}"

    if secret_name is not None:
        sec = validate_cloud_secret(secret_name)
        step["secretEnv"] = ["SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON"]
        payload["availableSecrets"] = {
            "secretManager": [
                {
                    "versionName": f"projects/{proj}/secrets/{sec}/versions/latest",
                    "env": "SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON",
                }
            ]
        }

    return payload


def build_finalizer_cloudbuild_config(
    *,
    cloud_project: str,
    gcs_bucket: str,
    gcs_prefix: str,
    sweep_id: str,
    finalizer_image: str,
    dispatch_secret: str = DEFAULT_DISPATCH_SECRET,
    cloud_service_account: str | None = None,
    poll_timeout_s: int = DEFAULT_POLL_TIMEOUT_S,
) -> dict[str, Any]:
    """Build an E2_MEDIUM Finalizer Cloud Build config binding ONLY swe-ai-bench-gh-dispatch."""
    proj = validate_cloud_project(cloud_project)
    bkt = normalize_bucket_name(gcs_bucket)
    swp = validate_sweep_id(sweep_id)
    sec = validate_cloud_secret(dispatch_secret)
    validated_sa = _validate_service_account(cloud_service_account)
    bounded_timeout = max(300, min(43500, int(poll_timeout_s) + 300))

    payload: dict[str, Any] = {
        "steps": [
            {
                "name": finalizer_image,
                "args": [
                    "python3",
                    "-m",
                    "swe_ai_bench.cloud_finalizer",
                    "--bucket",
                    bkt,
                    "--prefix",
                    gcs_prefix,
                    "--sweep-id",
                    swp,
                ],
                "secretEnv": ["SWE_AI_BENCH_GH_DISPATCH_TOKEN"],
                "env": ["CLOUD_BUILD_ID=$BUILD_ID"],
            }
        ],
        "availableSecrets": {
            "secretManager": [
                {
                    "versionName": f"projects/{proj}/secrets/{sec}/versions/latest",
                    "env": "SWE_AI_BENCH_GH_DISPATCH_TOKEN",
                }
            ]
        },
        "options": {
            "machineType": "E2_MEDIUM",
            "logging": "CLOUD_LOGGING_ONLY",
        },
        "timeout": f"{bounded_timeout}s",
    }
    if validated_sa is not None:
        payload["serviceAccount"] = f"projects/{proj}/serviceAccounts/{validated_sa}"
    return payload


def _extract_cloud_build_id(stdout: str) -> str:
    stripped = stdout.strip()
    if stripped:
        try:
            data = json.loads(stripped)
            if isinstance(data, list) and data and isinstance(data[0], dict):
                data = data[0]
            if isinstance(data, dict):
                if isinstance(data.get("id"), str) and data["id"].strip():
                    return data["id"].strip()
                meta = data.get("metadata")
                if isinstance(meta, dict) and isinstance(meta.get("build"), dict):
                    bid = meta["build"].get("id")
                    if isinstance(bid, str) and bid.strip():
                        return bid.strip()
        except json.JSONDecodeError:
            pass
    m = re.search(r"\b([a-f0-9]{8}-[a-f0-9-]{27}|[A-Za-z0-9._:-]{6,128})\b", stripped)
    if m:
        return m.group(1)
    raise CloudRuntimeError(f"Unable to parse Cloud Build ID from gcloud output: {stripped!r}")


def _submit_cloud_build_async(
    *,
    cloud_project: str,
    cloud_region: str,
    config_dict: dict[str, Any],
    work_dir: Path,
    filename: str,
) -> str:
    cfg_path = work_dir / filename
    cfg_path.write_text(render_cloudbuild_yaml(config_dict), encoding="utf-8")
    res = _run_gcloud(
        [
            "gcloud",
            "builds",
            "submit",
            "--no-source",
            "--async",
            "--project",
            cloud_project,
            "--region",
            cloud_region,
            "--config",
            str(cfg_path),
            "--format=json",
        ],
        timeout=120,
    )
    if res.returncode != 0:
        raise CloudRuntimeError(
            f"gcloud builds submit failed ({filename}): {res.stderr.strip()}"
        )
    return _extract_cloud_build_id(res.stdout)


def _upload_to_gcs(local_path: Path, gcs_uri: str) -> None:
    res = _run_gcloud(["gcloud", "storage", "cp", str(local_path), gcs_uri], timeout=300)
    if res.returncode != 0:
        raise CloudRuntimeError(f"Failed to upload {local_path} to {gcs_uri}: {res.stderr.strip()}")


def _upload_initial_queued_status(
    *,
    manifest: ShardManifest,
    cloud_build_id: str,
    gcs_bucket: str,
    gcs_prefix: str,
    stage_dir: Path,
    filename: str,
) -> None:
    status = ShardStatus(
        sweep_id=manifest.sweep_id,
        shard_id=manifest.shard_id,
        config_id=manifest.config_id,
        harness=manifest.harness,
        cloud_build_id=cloud_build_id,
        state="QUEUED",
        tasks_total=max(1, len(manifest.task_ids) * manifest.repeats),
        tasks_completed=0,
        tasks_passed=0,
        harness_image=manifest.harness_image,
        harness_version=None,
        updated_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        error=None,
    )
    validated = ShardStatus.from_dict(status.to_dict())
    s_path = stage_dir / filename
    s_path.write_text(json.dumps(validated.to_dict(), indent=2) + "\n", encoding="utf-8")
    _upload_to_gcs(s_path, f"gs://{gcs_bucket}/{gcs_prefix}/status/{manifest.shard_id}.json")


def _make_shard_id(prefix_parts: tuple[str, ...], idx: int) -> str:
    raw = ":".join([*prefix_parts, f"s{idx}"])
    cleaned = _SAFE_SHARD_CHARS_RE.sub("_", raw).strip(".")
    if len(cleaned) > 128:
        suffix = f":s{idx}"
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
        cleaned = f"{cleaned[: 128 - len(suffix) - 9]}-{digest}{suffix}"
    return validate_shard_id(cleaned)


def _shard_tasks_for_entries(
    *,
    entries: list[MatrixEntry],
    tasks: list[TaskSpec],
    max_parallel: int,
    prefix_fn: Any = None,
) -> list[tuple[MatrixEntry, list[TaskSpec], str]]:
    if not entries or not tasks:
        return []
    splits_per_entry = max(1, min(len(tasks), max_parallel // len(entries)))
    shards: list[tuple[MatrixEntry, list[TaskSpec], str]] = []
    for entry in entries:
        chunks: list[list[TaskSpec]] = [[] for _ in range(splits_per_entry)]
        for i, task in enumerate(tasks):
            chunks[i % splits_per_entry].append(task)
        for s_idx, chunk in enumerate(chunks):
            if not chunk:
                continue
            parts = prefix_fn(entry) if prefix_fn is not None else (entry.config_id,)
            shard_id = _make_shard_id(tuple(parts), s_idx)
            shards.append((entry, chunk, shard_id))
    return shards


def _serialize_matrix_entry(entry: MatrixEntry) -> dict[str, Any]:
    data: dict[str, Any] = {
        "tool": entry.tool,
        "model": entry.model,
        "env": dict(entry.env),
    }
    if entry.command_template is not None:
        data["command_template"] = entry.command_template
    if entry.id is not None:
        data["id"] = entry.id
    if entry.label is not None:
        data["label"] = entry.label
    if entry.canonical_model is not None:
        data["canonical_model"] = entry.canonical_model
    if entry.argv is not None:
        data["argv"] = list(entry.argv)
    if entry.timeout_seconds is not None:
        data["timeout_seconds"] = entry.timeout_seconds
    if entry.pricing is not None:
        data["pricing"] = dict(entry.pricing)
    if entry.image is not None:
        data["image"] = entry.image
    if entry.machine_type is not None:
        data["machine_type"] = entry.machine_type
    if entry.cloud_secret is not None:
        data["cloud_secret"] = entry.cloud_secret
    return data


def _resolve_timeout_value(timeout_seconds: int | str) -> int:
    if timeout_seconds == "auto":
        return 600
    return int(timeout_seconds)


def run_cloud_build(
    *,
    repo_path: Path,
    tasks_dir: Path,
    tasks: list[TaskSpec],
    matrix: list[MatrixEntry],
    output_dir: Path,
    test_cmd: list[str],
    lint_cmd: list[str] | None = None,
    timeout_seconds: int | str = 600,
    repeats: int = 1,
    concurrency: int = 1,
    pricing_overrides: dict[str, dict[str, float]] | None = None,
    sandbox_isolation: str = "hooks",
    strict_tasks: bool = False,
    isolate_global_config: bool = False,
    cloud_project: str | None = None,
    cloud_region: str = DEFAULT_CLOUD_REGION,
    cloud_bucket: str | None = None,
    cloud_registry: str | None = None,
    cloud_service_account: str | None = None,
    cloud_machine_type: str = DEFAULT_CLOUD_MACHINE_TYPE,
    cloud_max_parallel: int = DEFAULT_CLOUD_MAX_PARALLEL,
    cloud_secret_prefix: str = DEFAULT_SECRET_PREFIX,
    cloud_base_image: str | None = None,
    cloud_image_tag: str | None = None,
    cloud_finalize_dispatch: str | None = None,
    cloud_hybrid_local: list[str] | None = None,
    cloud_artifacts: str = "full",
    cloud_dry_run: bool = False,
    cloud_wait: bool = False,
    sweep_id: str | None = None,
) -> int:
    if not cloud_project:
        raise CloudValidationError("--cloud-project is required when --backend cloud-build.")
    if not cloud_bucket:
        raise CloudValidationError("--cloud-bucket is required when --backend cloud-build.")

    proj = validate_cloud_project(cloud_project)
    region = _validate_cloud_region(cloud_region)
    bucket = normalize_bucket_name(cloud_bucket)
    registry = (
        cloud_registry.strip().rstrip("/")
        if cloud_registry
        else default_cloud_registry(proj, region)
    )
    default_mtype = validate_cloud_machine_type(cloud_machine_type)
    if isinstance(cloud_max_parallel, bool) or not (1 <= cloud_max_parallel <= MAX_CLOUD_MAX_PARALLEL):
        raise CloudValidationError(
            f"--cloud-max-parallel must be between 1 and {MAX_CLOUD_MAX_PARALLEL}."
        )
    if cloud_artifacts not in {"full", "minimal"}:
        raise CloudValidationError("--cloud-artifacts must be 'full' or 'minimal'.")
    if cloud_image_tag is not None:
        validate_image_tag(cloud_image_tag)
    dispatch_repo = validate_dispatch_repo(cloud_finalize_dispatch) if cloud_finalize_dispatch else None
    resolved_sweep_id = validate_sweep_id(sweep_id) if sweep_id else _generate_sweep_id()
    gcs_prefix = f"sweeps/{resolved_sweep_id}"

    # Partition hybrid-local vs remote entries using canonical alias normalization
    hybrid_targets: set[str] = set()
    for raw_tool in cloud_hybrid_local or []:
        t_low = raw_tool.strip().lower()
        if t_low:
            hybrid_targets.add(t_low)
            norm = normalize_canonical_harness(t_low)
            if norm != "custom":
                hybrid_targets.add(norm)

    local_entries: list[MatrixEntry] = []
    remote_entries: list[MatrixEntry] = []
    for entry in matrix:
        e_low = entry.tool.strip().lower()
        e_norm = normalize_canonical_harness(entry.tool)
        if e_low in hybrid_targets or (e_norm != "custom" and e_norm in hybrid_targets):
            local_entries.append(entry)
        else:
            remote_entries.append(entry)

    # Validate custom harness image contract & resolve per-entry images + secrets
    entry_plans: dict[str, tuple[str, str, str, str | None]] = {}
    secrets_to_verify: dict[str, str] = {}
    for entry in remote_entries:
        norm_h, raw_img = _resolve_entry_image_ref(
            entry,
            cloud_registry=registry,
            cloud_base_image=cloud_base_image,
            cloud_image_tag=cloud_image_tag,
        )
        mtype = validate_cloud_machine_type(entry.machine_type) if entry.machine_type else default_mtype
        if norm_h == "custom":
            sec_name = validate_cloud_secret(entry.cloud_secret) if entry.cloud_secret else None
        else:
            sec_name = (
                validate_cloud_secret(entry.cloud_secret)
                if entry.cloud_secret
                else default_secret_name(norm_h, cloud_secret_prefix)
            )
        if sec_name is not None:
            secrets_to_verify[sec_name] = norm_h
        entry_plans[entry.config_id] = (norm_h, raw_img, mtype, sec_name)

    if dispatch_repo is not None and remote_entries:
        secrets_to_verify[DEFAULT_DISPATCH_SECRET] = "claude"

    # Pre-flight Secret Manager & IAM validation before creating GCS inputs or submitting builds
    if not cloud_dry_run and secrets_to_verify:
        sa = _resolve_cloud_build_sa(proj, cloud_service_account)
        policy_cache: list[str | None] = [None]
        for sec_name, rem_h in secrets_to_verify.items():
            ok, msg = _verify_single_secret_ready(
                cloud_project=proj,
                secret_name=sec_name,
                sa=sa,
                remediation_harness=rem_h,
                project_policy_cache=policy_cache,
            )
            if not ok:
                raise CloudValidationError(msg)

    # Resolve immutable @sha256:... image digests for every remote entry
    resolved_images: dict[str, str] = {}
    for entry in remote_entries:
        _, raw_img, _, _ = entry_plans[entry.config_id]
        resolved_images[entry.config_id] = resolve_image_digest(raw_img)

    # Shard tasks across remote entries
    shards = _shard_tasks_for_entries(
        entries=remote_entries,
        tasks=tasks,
        max_parallel=cloud_max_parallel,
    )

    eff_timeout_s = _resolve_timeout_value(timeout_seconds)
    verify_timeout_s = max(120, eff_timeout_s)

    with tempfile.TemporaryDirectory(prefix="swe_cb_stage_") as tmp_str:
        stage_dir = Path(tmp_str)
        bundle_path = stage_dir / "repo.bundle"
        tasks_tar_path = stage_dir / "tasks.tar.gz"

        if remote_entries:
            build_truncated_git_bundle(repo_path, tasks, bundle_path)
            _pack_tasks_tarball(tasks_dir, tasks, tasks_tar_path)

        shard_plans: list[tuple[ShardManifest, dict[str, Any]]] = []
        for entry, chunk, shard_id in shards:
            norm_h, _, mtype, sec_name = entry_plans[entry.config_id]
            img_digest = resolved_images[entry.config_id]
            manifest = ShardManifest(
                schema_version="1",
                sweep_id=resolved_sweep_id,
                shard_id=shard_id,
                config_id=entry.config_id,
                harness=norm_h,
                matrix_entry=_serialize_matrix_entry(entry),
                task_ids=[t.task_id for t in chunk],
                gcs_bucket=bucket,
                gcs_prefix=gcs_prefix,
                repo_bundle_rel="inputs/repo.bundle",
                tasks_archive_rel="inputs/tasks.tar.gz",
                cloud_machine_type=mtype,
                harness_image=img_digest,
                artifacts_mode=cloud_artifacts,
                repeats=repeats,
                timeout_s=eff_timeout_s,
                verify_timeout_s=verify_timeout_s,
                cloud_image_tag=cloud_image_tag,
                litellm_config_rel=None,
                language=None,
                suite_id=None,
            )
            ShardManifest.from_dict(manifest.to_dict())
            cb_cfg = build_worker_cloudbuild_config(
                cloud_project=proj,
                gcs_bucket=bucket,
                gcs_prefix=gcs_prefix,
                sweep_id=resolved_sweep_id,
                shard_id=shard_id,
                harness=norm_h,
                harness_image=img_digest,
                machine_type=mtype,
                secret_name=sec_name,
                cloud_service_account=cloud_service_account,
                test_cmd=test_cmd,
                lint_cmd=lint_cmd,
                sandbox_isolation=sandbox_isolation,
                isolate_global_config=True,  # Spec §3.4.A.4 enforces isolated global agent config remotely
                timeout_s=max(3600, len(chunk) * repeats * eff_timeout_s + 600),
            )
            shard_plans.append((manifest, cb_cfg))

        if cloud_dry_run:
            plan_lines = [
                f"[DRY RUN] Cloud Build sweep_id={resolved_sweep_id}",
                f"  GCS inputs prefix: gs://{bucket}/{gcs_prefix}/inputs/",
                f"  Truncated git bundle: {bundle_path} (verified)" if remote_entries else "  Remote shards: 0",
            ]
            if local_entries:
                plan_lines.append(
                    "  Hybrid-local entries (IsolatedGlobalAgentEnv): "
                    + ", ".join(e.config_id for e in local_entries)
                )
            for manifest, _ in shard_plans:
                plan_lines.append(
                    f"  Shard {manifest.shard_id}: image={manifest.harness_image} "
                    f"machine={manifest.cloud_machine_type} tasks={len(manifest.task_ids)} "
                    f"-> gcloud builds submit --no-source --async --project {proj} --region {region}"
                )
            if dispatch_repo is not None and shard_plans:
                plan_lines.append(
                    f"  Finalizer (E2_MEDIUM): dispatch_repo={dispatch_repo} "
                    f"-> gcloud builds submit --no-source --async --project {proj} --region {region}"
                )
            print("\n".join(plan_lines))
            return 0

        worker_build_ids: list[str] = []
        shard_ids: list[str] = []
        if shard_plans:
            _upload_to_gcs(bundle_path, f"gs://{bucket}/{gcs_prefix}/inputs/repo.bundle")
            _upload_to_gcs(tasks_tar_path, f"gs://{bucket}/{gcs_prefix}/inputs/tasks.tar.gz")
            for idx, (manifest, cb_cfg) in enumerate(shard_plans):
                m_path = stage_dir / f"shard_{idx}.json"
                m_path.write_text(manifest.to_json(), encoding="utf-8")
                _upload_to_gcs(
                    m_path,
                    f"gs://{bucket}/{gcs_prefix}/inputs/shards/{manifest.shard_id}.json",
                )
                bid = _submit_cloud_build_async(
                    cloud_project=proj,
                    cloud_region=region,
                    config_dict=cb_cfg,
                    work_dir=stage_dir,
                    filename=f"cb_worker_{idx}.yaml",
                )
                _upload_initial_queued_status(
                    manifest=manifest,
                    cloud_build_id=bid,
                    gcs_bucket=bucket,
                    gcs_prefix=gcs_prefix,
                    stage_dir=stage_dir,
                    filename=f"status_{idx}.json",
                )
                worker_build_ids.append(bid)
                shard_ids.append(manifest.shard_id)

        if dispatch_repo is not None and shard_plans:
            fin_manifest = FinalizerManifest(
                schema_version="1",
                sweep_id=resolved_sweep_id,
                cloud_project=proj,
                cloud_region=region,
                gcs_bucket=bucket,
                gcs_prefix=gcs_prefix,
                worker_build_ids=worker_build_ids,
                shard_ids=shard_ids,
                suites=[
                    SuiteSummary(
                        language="python",
                        repo_slug=repo_path.name or "repo",
                        task_count=len(tasks),
                        suite_hash=_compute_suite_hash(tasks),
                    )
                ],
                trigger_reason="manual",
                swe_ai_bench_version=__version__,
                dispatch_repo=dispatch_repo,
                poll_interval_s=DEFAULT_POLL_INTERVAL_S,
                poll_timeout_s=DEFAULT_POLL_TIMEOUT_S,
            )
            FinalizerManifest.from_dict(fin_manifest.to_dict())
            fin_path = stage_dir / "finalizer.json"
            fin_path.write_text(fin_manifest.to_json(), encoding="utf-8")
            _upload_to_gcs(fin_path, f"gs://{bucket}/{gcs_prefix}/inputs/finalizer.json")
            fin_cfg = build_finalizer_cloudbuild_config(
                cloud_project=proj,
                gcs_bucket=bucket,
                gcs_prefix=gcs_prefix,
                sweep_id=resolved_sweep_id,
                finalizer_image=shard_plans[0][0].harness_image,
                cloud_service_account=cloud_service_account,
            )
            _submit_cloud_build_async(
                cloud_project=proj,
                cloud_region=region,
                config_dict=fin_cfg,
                work_dir=stage_dir,
                filename="cb_finalizer.yaml",
            )

    if local_entries:
        orchestrator = BenchmarkOrchestrator(
            repo_path=repo_path,
            tasks=tasks,
            matrix=local_entries,
            output_dir=output_dir,
            test_cmd=test_cmd,
            lint_cmd=lint_cmd,
            timeout_seconds=timeout_seconds,
            tasks_dir=tasks_dir,
            repeats=repeats,
            concurrency=concurrency,
            pricing_overrides=pricing_overrides,
            sandbox_isolation=sandbox_isolation,
            strict_tasks=strict_tasks,
            isolate_global_config=True,
        )
        orchestrator.run_all()

    print(
        f"Submitted Cloud Build sweep '{resolved_sweep_id}' ({len(shard_ids)} shard(s)).\n"
        f"Check status: swe-ai-bench cloud status --sweep-id {resolved_sweep_id} --cloud-bucket {bucket}"
    )

    if cloud_wait and shard_ids:
        status_rc = cloud_status(
            sweep_id=resolved_sweep_id,
            cloud_bucket=bucket,
            cloud_project=proj,
            cloud_region=region,
            follow=True,
        )
        if status_rc != 0:
            return status_rc
        return cloud_merge(
            sweep_id=resolved_sweep_id,
            cloud_bucket=bucket,
            output_dir=output_dir,
            tasks_dir=tasks_dir,
            include_artifacts=(cloud_artifacts == "full"),
        )
    return 0


def _compute_suite_hash(tasks: list[TaskSpec]) -> str:
    h = hashlib.sha256()
    for t in sorted(tasks, key=lambda x: x.task_id):
        h.update(t.task_id.encode("utf-8"))
        h.update(b":")
        h.update(t.base_commit.encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()[:32]


def _build_minimal_prebake_context(
    source_root: Path,
    tmp_dir: Path,
    target_dockerfile: Path | None,
) -> tuple[Path, str | None]:
    """Copy minimal build context (pyproject/README/LICENSE/src/docker) so prebake skips .git & bench-*."""
    if not (source_root / "pyproject.toml").is_file() or not (source_root / "docker").is_dir():
        return source_root, (str(target_dockerfile) if target_dockerfile is not None else None)

    ctx_dir = tmp_dir / "ctx"
    ctx_dir.mkdir(parents=True, exist_ok=True)
    for fname in ("pyproject.toml", "README.md", "LICENSE"):
        src_file = source_root / fname
        if src_file.is_file():
            shutil.copy2(src_file, ctx_dir / fname)
    for dname in ("src", "docker"):
        src_dir = source_root / dname
        if src_dir.is_dir():
            shutil.copytree(
                src_dir,
                ctx_dir / dname,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
                dirs_exist_ok=True,
            )
    overlay_rel: str | None = None
    if target_dockerfile is not None:
        docker_dir = ctx_dir / "docker"
        docker_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(target_dockerfile, docker_dir / "Dockerfile.target")
        overlay_rel = "docker/Dockerfile.target"
    return ctx_dir, overlay_rel


def cloud_prebake(
    *,
    cloud_project: str,
    cloud_region: str = DEFAULT_CLOUD_REGION,
    cloud_bucket: str | None = None,
    cloud_registry: str | None = None,
    harness: str = "all",
    target_dockerfile: Path | None = None,
    image_tag: str | None = None,
    promote_latest: bool | None = None,
    repo_root: Path | None = None,
) -> int:
    proj = validate_cloud_project(cloud_project)
    region = _validate_cloud_region(cloud_region)
    norm_bucket = normalize_bucket_name(cloud_bucket) if cloud_bucket else None
    registry = (
        cloud_registry.strip().rstrip("/")
        if cloud_registry
        else default_cloud_registry(proj, region)
    )
    raw_h = harness.strip().lower()
    if raw_h == "all":
        harnesses = list(sorted(CANONICAL_HARNESSES))
    else:
        norm = _normalize_auth_harness(raw_h)
        if norm not in CANONICAL_HARNESSES:
            raise CloudValidationError(f"Unsupported prebake harness: {harness!r}")
        harnesses = [norm]

    if image_tag is not None:
        validate_image_tag(image_tag)
    if target_dockerfile is not None:
        if not target_dockerfile.is_file() or os.path.islink(target_dockerfile):
            raise CloudValidationError(
                f"--target-dockerfile must be a regular existing file: {target_dockerfile}"
            )

    should_promote = (
        bool(promote_latest) if promote_latest is not None else (image_tag is None)
    )
    source_root = (repo_root or Path.cwd()).resolve()
    base_tag = image_tag or f"v{__version__}-base"
    base_image = f"{registry}/base:{base_tag}"
    staging_args = (
        [f"--gcs-source-staging-dir=gs://{norm_bucket}/prebake-staging"]
        if norm_bucket is not None
        else []
    )
    prebake_options = {
        "machineType": DEFAULT_CLOUD_MACHINE_TYPE,
        "logging": "CLOUD_LOGGING_ONLY",
    }

    with tempfile.TemporaryDirectory(prefix="swe_prebake_") as tmp_str:
        tmp_dir = Path(tmp_str)
        ctx_dir, overlay_rel = _build_minimal_prebake_context(source_root, tmp_dir, target_dockerfile)

        base_steps: list[dict[str, Any]] = [
            {
                "name": "gcr.io/cloud-builders/docker",
                "args": ["build", "-f", "docker/Dockerfile.base", "-t", base_image, "."],
            },
            {
                "name": "gcr.io/cloud-builders/docker",
                "args": ["push", base_image],
            },
        ]
        effective_base = base_image
        if overlay_rel is not None:
            overlay_tag = image_tag or f"v{__version__}-overlay"
            effective_base = f"{registry}/base:{overlay_tag}-target"
            base_steps.extend(
                [
                    {
                        "name": "gcr.io/cloud-builders/docker",
                        "args": [
                            "build",
                            "-f",
                            overlay_rel,
                            "--build-arg",
                            f"BASE_IMAGE={base_image}",
                            "-t",
                            effective_base,
                            ".",
                        ],
                    },
                    {
                        "name": "gcr.io/cloud-builders/docker",
                        "args": ["push", effective_base],
                    },
                ]
            )

        base_cfg_path = tmp_dir / "cb_base.yaml"
        base_cfg_path.write_text(
            render_cloudbuild_yaml(
                {
                    "steps": base_steps,
                    "images": [effective_base],
                    "options": prebake_options,
                }
            ),
            encoding="utf-8",
        )
        base_res = _run_gcloud(
            [
                "gcloud",
                "builds",
                "submit",
                "--project",
                proj,
                "--region",
                region,
                *staging_args,
                "--config",
                str(base_cfg_path),
                str(ctx_dir),
            ],
            timeout=1800,
        )
        if base_res.returncode != 0:
            raise CloudRuntimeError(f"Base image prebake failed: {base_res.stderr.strip()}")

        for h in harnesses:
            h_tag = image_tag or f"v{__version__}-{h}"
            target_image = f"{registry}/harness-{h}:{h_tag}"
            harness_check = (
                "claude --version && /opt/litellm-venv/bin/litellm --help >/dev/null"
                if h == "claude"
                else (
                    "codex --version && codex exec --help >/dev/null"
                    if h == "codex"
                    else "agy --version && agy --help >/dev/null"
                )
            )
            smoke_cmd = (
                "id -u | grep -qx 1000 && swe-ai-bench --version && "
                "command -v lsof >/dev/null && rg --version >/dev/null && fd --version >/dev/null && jq --version >/dev/null && "
                "make --version >/dev/null && go version >/dev/null && uv --version >/dev/null && mise --version >/dev/null && "
                + harness_check
            )
            cred_env_json = json.dumps(
                {
                    "schema_version": "1",
                    "harness": h,
                    "mode": "api-key",
                    "env_vars": {"SMOKE_CRED_CHECK": "ok"},
                    "files": [],
                },
                separators=(",", ":"),
            )
            cred_probe = (
                "import os; "
                "assert os.environ['HOME'] == '/dev/shm/swe-ai-bench-creds'; "
                "assert 'SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON' not in os.environ; "
                "assert os.environ.get('SMOKE_CRED_CHECK') == 'ok'"
            )
            h_cfg = {
                "steps": [
                    {
                        "name": "gcr.io/cloud-builders/docker",
                        "args": [
                            "build",
                            "-f",
                            f"docker/Dockerfile.{h}",
                            "--build-arg",
                            f"BASE_IMAGE={effective_base}",
                            "--build-arg",
                            f"PACKAGE_VERSION={__version__}",
                            "-t",
                            target_image,
                            ".",
                        ],
                    },
                    {
                        "name": "gcr.io/cloud-builders/docker",
                        "args": ["push", target_image],
                    },
                    {
                        "name": target_image,
                        "args": ["bash", "-ec", smoke_cmd],
                    },
                    {
                        "name": target_image,
                        "entrypoint": "bash",
                        "args": [
                            "-ec",
                            (
                                f"SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON={shlex.quote(cred_env_json)} "
                                f"/usr/local/bin/entrypoint.sh python3 -c {shlex.quote(cred_probe)} && "
                                "test ! -d /dev/shm/swe-ai-bench-creds"
                            ),
                        ],
                    },
                ],
                "images": [target_image],
                "options": prebake_options,
            }
            h_cfg_path = tmp_dir / f"cb_{h}.yaml"
            h_cfg_path.write_text(render_cloudbuild_yaml(h_cfg), encoding="utf-8")
            h_res = _run_gcloud(
                [
                    "gcloud",
                    "builds",
                    "submit",
                    "--project",
                    proj,
                    "--region",
                    region,
                    *staging_args,
                    "--config",
                    str(h_cfg_path),
                    str(ctx_dir),
                ],
                timeout=1800,
            )
            if h_res.returncode != 0:
                raise CloudRuntimeError(f"Prebake failed for harness '{h}': {h_res.stderr.strip()}")

            if should_promote:
                latest_ref = f"{registry}/harness-{h}:latest"
                tag_res = _run_gcloud(
                    [
                        "gcloud",
                        "artifacts",
                        "docker",
                        "tags",
                        "add",
                        target_image,
                        latest_ref,
                        "--project",
                        proj,
                        "--quiet",
                    ],
                    timeout=120,
                )
                if tag_res.returncode != 0:
                    raise CloudRuntimeError(
                        f"Failed to promote {latest_ref}: {tag_res.stderr.strip()}"
                    )
            print(f"Prebaked {target_image} (promote_latest={should_promote}).")

    return 0


def _cat_gcs_with_retry(
    uri: str,
    *,
    attempts: int = 3,
    backoff_s: float = 0.5,
) -> subprocess.CompletedProcess[str]:
    total = max(1, attempts)
    last_res = _run_gcloud(["gcloud", "storage", "cat", uri], timeout=60)
    for attempt in range(1, total):
        if last_res.returncode == 0:
            return last_res
        time.sleep(backoff_s * attempt)
        last_res = _run_gcloud(["gcloud", "storage", "cat", uri], timeout=60)
    return last_res


def _fetch_shard_statuses(bucket: str, sweep_id: str) -> list[ShardStatus]:
    prefix_uri = f"gs://{bucket}/sweeps/{sweep_id}/status/"
    ls_res = _run_gcloud(["gcloud", "storage", "ls", prefix_uri], timeout=60)
    if ls_res.returncode != 0:
        raise CloudRuntimeError(
            f"Failed to list sweep status objects at {prefix_uri}: {ls_res.stderr.strip()}"
        )
    uris = [ln.strip() for ln in ls_res.stdout.splitlines() if ln.strip().endswith(".json")]
    if not uris:
        raise CloudRuntimeError(f"No ShardStatus objects found under {prefix_uri}.")

    statuses: list[ShardStatus] = []
    for uri in sorted(uris):
        cat_res = _cat_gcs_with_retry(uri)
        if cat_res.returncode != 0:
            raise CloudRuntimeError(f"Failed to read {uri}: {cat_res.stderr.strip()}")
        try:
            obj = json.loads(cat_res.stdout)
            statuses.append(ShardStatus.from_dict(obj))
        except (json.JSONDecodeError, SchemaValidationError) as exc:
            raise CloudRuntimeError(f"Invalid ShardStatus JSON in {uri}: {exc}") from exc
    return statuses


def _format_status_table(statuses: list[ShardStatus]) -> str:
    lines = ["SHARD_ID | HARNESS | STATE | DONE/TOTAL | PASSED | BUILD_ID | UPDATED"]
    for s in statuses:
        bid = s.cloud_build_id or "-"
        lines.append(
            f"{s.shard_id} | {s.harness} | {s.state} | {s.tasks_completed}/{s.tasks_total} | "
            f"{s.tasks_passed} | {bid} | {s.updated_at}"
        )
    return "\n".join(lines)


def _reconcile_statuses_with_cloud_build(
    statuses: list[ShardStatus],
    *,
    bucket: str,
    sweep_id: str,
    project: str,
    region: str,
) -> list[ShardStatus]:
    reconciled: list[ShardStatus] = []
    for s in statuses:
        if s.state in _TERMINAL_SHARD_STATES or not s.cloud_build_id:
            reconciled.append(s)
            continue
        desc = _run_gcloud(
            [
                "gcloud",
                "builds",
                "describe",
                s.cloud_build_id,
                "--project",
                project,
                "--region",
                region,
                "--format=json",
            ],
            timeout=60,
        )
        if desc.returncode != 0:
            reconciled.append(s)
            continue
        try:
            payload = json.loads(desc.stdout or "{}")
        except json.JSONDecodeError:
            reconciled.append(s)
            continue
        if not isinstance(payload, dict):
            reconciled.append(s)
            continue
        cb_status = str(payload.get("status", "")).strip().upper()
        if cb_status not in _CB_TERMINAL_STATUSES:
            reconciled.append(s)
            continue

        # Re-read GCS status once in case the worker uploaded terminal status just before Cloud Build exited
        uri = f"gs://{bucket}/sweeps/{sweep_id}/status/{s.shard_id}.json"
        cat_res = _cat_gcs_with_retry(uri)
        if cat_res.returncode == 0:
            try:
                fresh = ShardStatus.from_dict(json.loads(cat_res.stdout))
                if fresh.state in _TERMINAL_SHARD_STATES:
                    reconciled.append(fresh)
                    continue
            except (json.JSONDecodeError, SchemaValidationError):
                pass

        mapped_state = "TIMEOUT" if cb_status == "TIMEOUT" else "FAILED"
        reconciled.append(
            replace(
                s,
                state=mapped_state,
                error=f"Cloud Build ended with status {cb_status} without terminal shard status",
            )
        )
    return reconciled


def cloud_status(
    *,
    sweep_id: str,
    cloud_bucket: str,
    shard: str | None = None,
    cloud_project: str | None = None,
    cloud_region: str = DEFAULT_CLOUD_REGION,
    follow: bool = False,
    poll_seconds: int = 10,
) -> int:
    swp = validate_sweep_id(sweep_id)
    bkt = normalize_bucket_name(cloud_bucket)
    if shard is not None:
        validate_shard_id(shard)
        if not cloud_project:
            raise CloudValidationError("--shard requires --cloud-project.")
    proj = validate_cloud_project(cloud_project) if cloud_project else None
    region = _validate_cloud_region(cloud_region)
    interval = max(1, int(poll_seconds))

    while True:
        statuses = _fetch_shard_statuses(bkt, swp)
        if proj is not None:
            statuses = _reconcile_statuses_with_cloud_build(
                statuses,
                bucket=bkt,
                sweep_id=swp,
                project=proj,
                region=region,
            )
        print(_format_status_table(statuses), flush=True)

        if shard is not None:
            matched = [s for s in statuses if s.shard_id == shard]
            if not matched:
                raise CloudRuntimeError(f"Shard '{shard}' not found in sweep '{swp}'.")
            target = matched[0]
            if target.cloud_build_id and proj:
                log_cmd = [
                    "gcloud",
                    "builds",
                    "log",
                    target.cloud_build_id,
                    "--project",
                    proj,
                    "--region",
                    region,
                ]
                if follow:
                    log_cmd.append("--stream")
                log_res = _run_gcloud(log_cmd, timeout=600)
                if log_res.stdout:
                    print(log_res.stdout, end="", flush=True)
                if log_res.returncode != 0:
                    raise CloudRuntimeError(
                        f"Failed to fetch Cloud Build log for {target.cloud_build_id}: {log_res.stderr.strip()}"
                    )
            break

        if not follow or all(s.state in _TERMINAL_SHARD_STATES for s in statuses):
            break
        time.sleep(interval)

    if follow and shard is None and any(s.state != "COMPLETE" for s in statuses):
        return 1
    return 0


def _validate_confined_artifact_rel(rel: str) -> Path:
    if not rel or "\x00" in rel or rel.startswith("/") or "\\" in rel:
        raise CloudValidationError(f"Invalid GCS artifact relative path: {rel!r}")
    parts = rel.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise CloudValidationError(f"Unsafe GCS artifact path traversal rejected: {rel!r}")
    return Path(*parts)


def cloud_merge(
    *,
    sweep_id: str,
    cloud_bucket: str,
    output_dir: Path,
    tasks_dir: Path | None = None,
    include_artifacts: bool = False,
) -> int:
    swp = validate_sweep_id(sweep_id)
    bkt = normalize_bucket_name(cloud_bucket)
    out_dir = output_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    results_prefix = f"gs://{bkt}/sweeps/{swp}/results/"
    ls_res = _run_gcloud(["gcloud", "storage", "ls", results_prefix], timeout=60)
    if ls_res.returncode != 0:
        raise CloudRuntimeError(
            f"Failed to list shard results at {results_prefix}: {ls_res.stderr.strip()}"
        )
    result_uris = [ln.strip() for ln in ls_res.stdout.splitlines() if ln.strip().endswith(".jsonl")]
    if not result_uris:
        raise CloudRuntimeError(f"No shard results.jsonl files found under {results_prefix}.")

    merged_by_key: dict[tuple[str, str, int], BenchmarkRunRecord] = {}
    shard_ids_by_key: dict[tuple[str, str, int], list[str]] = {}

    # Load any existing local hybrid results.jsonl first
    local_jsonl = out_dir / "results.jsonl"
    if local_jsonl.is_file():
        for rec in load_records_from_jsonl(local_jsonl):
            key = (rec.meta.task, rec.meta.config_id, rec.meta.trial_index)
            merged_by_key[key] = rec

    with tempfile.TemporaryDirectory(prefix="swe_merge_") as tmp_str:
        tmp_dir = Path(tmp_str)
        for idx, uri in enumerate(sorted(result_uris)):
            dst = tmp_dir / f"shard_{idx}.jsonl"
            cp_res = _run_gcloud(["gcloud", "storage", "cp", uri, str(dst)], timeout=120)
            if cp_res.returncode != 0:
                raise CloudRuntimeError(f"Failed to download {uri}: {cp_res.stderr.strip()}")
            shard_id = Path(uri).stem
            for rec in load_records_from_jsonl(dst):
                key = (rec.meta.task, rec.meta.config_id, rec.meta.trial_index)
                merged_by_key[key] = rec
                shard_ids_by_key.setdefault(key, []).append(shard_id)

    if include_artifacts:
        runs_root = (out_dir / "runs").resolve()
        runs_root.mkdir(parents=True, exist_ok=True)
        art_prefix = f"gs://{bkt}/sweeps/{swp}/artifacts/"
        art_ls = _run_gcloud(["gcloud", "storage", "ls", "-r", art_prefix], timeout=120)
        if art_ls.returncode == 0:
            expected_prefix = f"gs://{bkt}/sweeps/{swp}/artifacts/"
            for obj_uri in art_ls.stdout.splitlines():
                obj_uri = obj_uri.strip()
                if not obj_uri or obj_uri.endswith("/") or obj_uri.endswith(":"):
                    continue
                if not obj_uri.startswith(expected_prefix):
                    continue
                rel_str = obj_uri[len(expected_prefix) :]
                rel_path = _validate_confined_artifact_rel(rel_str)
                dest = (runs_root / rel_path).resolve()
                try:
                    dest.relative_to(runs_root)
                except ValueError as exc:
                    raise CloudValidationError(
                        f"Artifact destination escapes {runs_root}: {rel_str!r}"
                    ) from exc
                dest.parent.mkdir(parents=True, exist_ok=True)
                cp_art = _run_gcloud(["gcloud", "storage", "cp", obj_uri, str(dest)], timeout=120)
                if cp_art.returncode != 0:
                    raise CloudRuntimeError(
                        f"Failed to download artifact {obj_uri}: {cp_art.stderr.strip()}"
                    )
        for key, rec in merged_by_key.items():
            cand_sids = shard_ids_by_key.get(key) or []
            if cand_sids and rec.meta.artifact_dir:
                raw_leaf = Path(rec.meta.artifact_dir).name
                if raw_leaf:
                    matched_sid = next(
                        (sid for sid in reversed(cand_sids) if (runs_root / sid / raw_leaf).is_dir()),
                        None,
                    )
                    if matched_sid is not None:
                        merged_by_key[key] = replace(
                            rec,
                            meta=replace(rec.meta, artifact_dir=f"runs/{matched_sid}/{raw_leaf}"),
                        )

    ordered_records = list(merged_by_key.values())
    task_catalog = load_task_catalog(tasks_dir)
    paths = generate_reports(ordered_records, out_dir, task_catalog=task_catalog)
    print(
        f"Merged {len(ordered_records)} record(s) from sweep '{swp}' into {out_dir} "
        f"({paths['markdown']}, {paths['html']})."
    )
    return 0


def _load_suite_manifest(suite_manifest_path: Path) -> list[dict[str, Any]]:
    if not suite_manifest_path.is_file():
        raise CloudValidationError(f"Suite manifest not found: {suite_manifest_path}")
    try:
        raw = json.loads(suite_manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise CloudValidationError(f"Invalid JSON in suite manifest {suite_manifest_path}: {exc}") from exc
    if isinstance(raw, dict):
        suites_raw = raw.get("suites")
    elif isinstance(raw, list):
        suites_raw = raw
    else:
        suites_raw = None
    if not isinstance(suites_raw, list) or not suites_raw:
        raise CloudValidationError("Suite manifest must contain a non-empty 'suites' array.")

    validated: list[dict[str, Any]] = []
    for idx, item in enumerate(suites_raw):
        if not isinstance(item, dict):
            raise CloudValidationError(f"Suite #{idx} must be a JSON object.")
        lang = item.get("language")
        if not isinstance(lang, str) or lang not in SUITE_LANGUAGES:
            raise CloudValidationError(
                f"Suite #{idx} language must be one of {sorted(SUITE_LANGUAGES)}."
            )
        repo_slug = item.get("repo_slug")
        if not isinstance(repo_slug, str) or not repo_slug.strip():
            raise CloudValidationError(f"Suite #{idx} requires non-empty 'repo_slug'.")
        tasks_dir_raw = item.get("tasks_dir")
        if not isinstance(tasks_dir_raw, str) or not tasks_dir_raw.strip():
            raise CloudValidationError(f"Suite #{idx} requires 'tasks_dir'.")
        if item.get("repo_url") is not None:
            _validate_suite_repo_url(str(item["repo_url"]))
        validated.append(dict(item))
    return validated


def cloud_leaderboard_run(
    *,
    suite_manifest: Path,
    matrix: list[MatrixEntry],
    cloud_project: str,
    cloud_bucket: str,
    cloud_region: str = DEFAULT_CLOUD_REGION,
    cloud_registry: str | None = None,
    cloud_service_account: str | None = None,
    cloud_image_tag: str | None = None,
    cloud_machine_type: str = DEFAULT_CLOUD_MACHINE_TYPE,
    cloud_max_parallel: int = DEFAULT_CLOUD_MAX_PARALLEL,
    cloud_secret_prefix: str = DEFAULT_SECRET_PREFIX,
    trigger_reason: str = "manual",
    cloud_finalize_dispatch: str | None = None,
    litellm_config: Path | None = None,
    sweep_id: str | None = None,
    cloud_dry_run: bool = False,
) -> int:
    proj = validate_cloud_project(cloud_project)
    region = _validate_cloud_region(cloud_region)
    bucket = normalize_bucket_name(cloud_bucket)
    registry = (
        cloud_registry.strip().rstrip("/")
        if cloud_registry
        else default_cloud_registry(proj, region)
    )
    default_mtype = validate_cloud_machine_type(cloud_machine_type)
    if isinstance(cloud_max_parallel, bool) or not (1 <= cloud_max_parallel <= MAX_CLOUD_MAX_PARALLEL):
        raise CloudValidationError(
            f"--cloud-max-parallel must be between 1 and {MAX_CLOUD_MAX_PARALLEL}."
        )
    if trigger_reason not in TRIGGER_REASONS:
        raise CloudValidationError(
            f"--trigger-reason must be one of {sorted(TRIGGER_REASONS)}."
        )
    if cloud_image_tag is not None:
        validate_image_tag(cloud_image_tag)

    raw_dispatch = cloud_finalize_dispatch or os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not raw_dispatch:
        raise CloudValidationError(
            "--cloud-finalize-dispatch <OWNER/REPO> (or GITHUB_REPOSITORY) is required for leaderboard-run."
        )
    dispatch_repo = validate_dispatch_repo(raw_dispatch)
    resolved_sweep_id = validate_sweep_id(sweep_id) if sweep_id else _generate_sweep_id()
    gcs_prefix = f"sweeps/{resolved_sweep_id}"

    suites = _load_suite_manifest(suite_manifest)
    manifest_dir = suite_manifest.resolve().parent

    if litellm_config is not None:
        if not litellm_config.is_file() or os.path.islink(litellm_config):
            raise CloudValidationError(f"LiteLLM config not found or symlink: {litellm_config}")
        litellm_rel: str | None = "inputs/litellm-models.yaml"
    else:
        litellm_rel = None

    # Validate matrix entries and resolve secrets/images
    entry_plans: dict[str, tuple[str, str, str, str | None]] = {}
    secrets_to_verify: dict[str, str] = {DEFAULT_DISPATCH_SECRET: "claude"}
    for entry in matrix:
        norm_h, raw_img = _resolve_entry_image_ref(
            entry,
            cloud_registry=registry,
            cloud_base_image=None,
            cloud_image_tag=cloud_image_tag,
        )
        mtype = validate_cloud_machine_type(entry.machine_type) if entry.machine_type else default_mtype
        if norm_h == "custom":
            sec_name = validate_cloud_secret(entry.cloud_secret) if entry.cloud_secret else None
        else:
            sec_name = (
                validate_cloud_secret(entry.cloud_secret)
                if entry.cloud_secret
                else default_secret_name(norm_h, cloud_secret_prefix)
            )
        if sec_name is not None:
            secrets_to_verify[sec_name] = norm_h
        entry_plans[entry.config_id] = (norm_h, raw_img, mtype, sec_name)

    if not cloud_dry_run:
        sa = _resolve_cloud_build_sa(proj, cloud_service_account)
        policy_cache: list[str | None] = [None]
        for sec_name, rem_h in secrets_to_verify.items():
            ok, msg = _verify_single_secret_ready(
                cloud_project=proj,
                secret_name=sec_name,
                sa=sa,
                remediation_harness=rem_h,
                project_policy_cache=policy_cache,
            )
            if not ok:
                raise CloudValidationError(msg)

    resolved_images = {
        entry.config_id: resolve_image_digest(entry_plans[entry.config_id][1])
        for entry in matrix
    }

    with tempfile.TemporaryDirectory(prefix="swe_lb_stage_") as tmp_str:
        stage_dir = Path(tmp_str)
        suite_summaries: list[SuiteSummary] = []
        suite_uploads: list[tuple[Path, str]] = []
        shard_plans: list[tuple[ShardManifest, dict[str, Any]]] = []

        for suite_idx, suite_obj in enumerate(suites):
            lang = str(suite_obj["language"])
            repo_slug = str(suite_obj["repo_slug"])
            suite_id = str(suite_obj.get("suite_id") or f"{lang}-{repo_slug.replace('/', '-')}")
            tasks_path = Path(str(suite_obj["tasks_dir"]))
            if not tasks_path.is_absolute():
                tasks_path = (manifest_dir / tasks_path).resolve()
            tasks = TaskLoader.load_tasks(tasks_path)
            if not tasks:
                raise CloudValidationError(f"No tasks found for suite '{lang}' in {tasks_path}.")

            if suite_obj.get("repo_path"):
                repo_path = Path(str(suite_obj["repo_path"]))
                if not repo_path.is_absolute():
                    repo_path = (manifest_dir / repo_path).resolve()
            elif suite_obj.get("repo_url"):
                repo_url = _validate_suite_repo_url(str(suite_obj["repo_url"]))
                repo_path = stage_dir / f"clone_{lang}_{suite_idx}"
                clone_res = subprocess.run(
                    ["git", "clone", "--", repo_url, str(repo_path)],
                    env=_clean_git_env(),
                    capture_output=True,
                    text=True,
                    shell=False,
                    check=False,
                    timeout=300,
                )
                if clone_res.returncode != 0:
                    raise CloudRuntimeError(
                        f"Failed to clone suite repo {repo_url}: {clone_res.stderr.strip()}"
                    )
            else:
                raise CloudValidationError(
                    f"Suite '{lang}' must specify 'repo_path' or 'repo_url'."
                )

            bundle_rel = f"inputs/suites/{lang}/repo.bundle"
            tasks_rel = f"inputs/suites/{lang}/tasks.tar.gz"
            bundle_local = stage_dir / f"{lang}_{suite_idx}_repo.bundle"
            tasks_local = stage_dir / f"{lang}_{suite_idx}_tasks.tar.gz"
            build_truncated_git_bundle(repo_path, tasks, bundle_local)
            _pack_tasks_tarball(tasks_path, tasks, tasks_local)
            suite_uploads.append((bundle_local, f"gs://{bucket}/{gcs_prefix}/{bundle_rel}"))
            suite_uploads.append((tasks_local, f"gs://{bucket}/{gcs_prefix}/{tasks_rel}"))

            suite_summaries.append(
                SuiteSummary(
                    language=lang,
                    repo_slug=repo_slug,
                    task_count=len(tasks),
                    suite_hash=_compute_suite_hash(tasks),
                )
            )

            test_cmd_raw = suite_obj.get("test_cmd")
            suite_test_cmd = (
                shlex.split(str(test_cmd_raw))
                if isinstance(test_cmd_raw, str) and test_cmd_raw.strip()
                else (
                    list(test_cmd_raw)
                    if isinstance(test_cmd_raw, list) and test_cmd_raw
                    else (["pytest", "-q"] if lang == "python" else ["go", "test", "-v", "./..."])
                )
            )

            per_suite_shards = _shard_tasks_for_entries(
                entries=matrix,
                tasks=tasks,
                max_parallel=max(1, cloud_max_parallel // len(suites)),
                prefix_fn=lambda e, l_name=lang: (l_name, e.config_id),
            )
            for entry, chunk, shard_id in per_suite_shards:
                norm_h, _, mtype, sec_name = entry_plans[entry.config_id]
                img_digest = resolved_images[entry.config_id]
                shard_lt_rel = litellm_rel if norm_h == "claude" else None
                manifest = ShardManifest(
                    schema_version="1",
                    sweep_id=resolved_sweep_id,
                    shard_id=shard_id,
                    config_id=entry.config_id,
                    harness=norm_h,
                    matrix_entry=_serialize_matrix_entry(entry),
                    task_ids=[t.task_id for t in chunk],
                    gcs_bucket=bucket,
                    gcs_prefix=gcs_prefix,
                    repo_bundle_rel=bundle_rel,
                    tasks_archive_rel=tasks_rel,
                    cloud_machine_type=mtype,
                    harness_image=img_digest,
                    artifacts_mode="full",
                    repeats=1,
                    timeout_s=600,
                    verify_timeout_s=600,
                    cloud_image_tag=cloud_image_tag,
                    litellm_config_rel=shard_lt_rel,
                    language=lang,
                    suite_id=suite_id[:64],
                )
                ShardManifest.from_dict(manifest.to_dict())
                cb_cfg = build_worker_cloudbuild_config(
                    cloud_project=proj,
                    gcs_bucket=bucket,
                    gcs_prefix=gcs_prefix,
                    sweep_id=resolved_sweep_id,
                    shard_id=shard_id,
                    harness=norm_h,
                    harness_image=img_digest,
                    machine_type=mtype,
                    secret_name=sec_name,
                    cloud_service_account=cloud_service_account,
                    test_cmd=suite_test_cmd,
                    sandbox_isolation="hooks",
                    isolate_global_config=True,
                    timeout_s=max(3600, len(chunk) * 600 + 600),
                )
                shard_plans.append((manifest, cb_cfg))

        if cloud_dry_run:
            print(
                f"[DRY RUN] leaderboard-run sweep_id={resolved_sweep_id} "
                f"suites={len(suite_summaries)} shards={len(shard_plans)} dispatch={dispatch_repo}"
            )
            return 0

        for local_f, gcs_uri in suite_uploads:
            _upload_to_gcs(local_f, gcs_uri)
        if litellm_config is not None and litellm_rel is not None:
            _upload_to_gcs(litellm_config, f"gs://{bucket}/{gcs_prefix}/{litellm_rel}")

        worker_build_ids: list[str] = []
        shard_ids: list[str] = []
        for idx, (manifest, cb_cfg) in enumerate(shard_plans):
            m_path = stage_dir / f"lb_shard_{idx}.json"
            m_path.write_text(manifest.to_json(), encoding="utf-8")
            _upload_to_gcs(
                m_path,
                f"gs://{bucket}/{gcs_prefix}/inputs/shards/{manifest.shard_id}.json",
            )
            bid = _submit_cloud_build_async(
                cloud_project=proj,
                cloud_region=region,
                config_dict=cb_cfg,
                work_dir=stage_dir,
                filename=f"cb_lb_worker_{idx}.yaml",
            )
            _upload_initial_queued_status(
                manifest=manifest,
                cloud_build_id=bid,
                gcs_bucket=bucket,
                gcs_prefix=gcs_prefix,
                stage_dir=stage_dir,
                filename=f"lb_status_{idx}.json",
            )
            worker_build_ids.append(bid)
            shard_ids.append(manifest.shard_id)

        fin_manifest = FinalizerManifest(
            schema_version="1",
            sweep_id=resolved_sweep_id,
            cloud_project=proj,
            cloud_region=region,
            gcs_bucket=bucket,
            gcs_prefix=gcs_prefix,
            worker_build_ids=worker_build_ids,
            shard_ids=shard_ids,
            suites=suite_summaries,
            trigger_reason=trigger_reason,
            swe_ai_bench_version=__version__,
            dispatch_repo=dispatch_repo,
            poll_interval_s=DEFAULT_POLL_INTERVAL_S,
            poll_timeout_s=DEFAULT_POLL_TIMEOUT_S,
        )
        FinalizerManifest.from_dict(fin_manifest.to_dict())
        fin_path = stage_dir / "finalizer.json"
        fin_path.write_text(fin_manifest.to_json(), encoding="utf-8")
        _upload_to_gcs(fin_path, f"gs://{bucket}/{gcs_prefix}/inputs/finalizer.json")

        fin_cfg = build_finalizer_cloudbuild_config(
            cloud_project=proj,
            gcs_bucket=bucket,
            gcs_prefix=gcs_prefix,
            sweep_id=resolved_sweep_id,
            finalizer_image=shard_plans[0][0].harness_image,
            cloud_service_account=cloud_service_account,
        )
        fin_build_id = _submit_cloud_build_async(
            cloud_project=proj,
            cloud_region=region,
            config_dict=fin_cfg,
            work_dir=stage_dir,
            filename="cb_lb_finalizer.yaml",
        )
        print(
            f"Submitted leaderboard sweep '{resolved_sweep_id}' "
            f"({len(shard_ids)} shard(s), finalizer_build_id={fin_build_id})."
        )
    return 0
