"""Pure-stdlib schemas, allowlists, and credential materialization for swe-ai-bench v1.8.0 Cloud Build."""

from __future__ import annotations

import argparse
import base64
import binascii
from dataclasses import asdict, dataclass, field
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import shlex
import stat
import sys
from typing import Any

from swe_ai_bench.models import normalize_canonical_harness

CREDENTIAL_ENVELOPE_ENV = "SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON"
DEFAULT_CREDS_DIR = "/dev/shm/swe-ai-bench-creds"

_DOT_GEMINI = ".gemini"
_DOT_CODEX = ".codex"

CREDENTIAL_ALLOWLISTED_REL_PATHS: frozenset[str] = frozenset(
    {
        "/".join((_DOT_CODEX, "auth.json")),
        "/".join((_DOT_GEMINI, "google_accounts.json")),
        "/".join((_DOT_GEMINI, "jetski-standalone-oauth-token")),
        "/".join((_DOT_GEMINI, "antigravity-unified-session")),
        "/".join((_DOT_GEMINI, "installation_id")),
        "/".join((_DOT_GEMINI, "antigravity-cli", "installation_id")),
        "/".join((_DOT_GEMINI, "antigravity-cli", "jetski_state.pbtxt")),
        "/".join((_DOT_GEMINI, "antigravity-cli", "settings.json")),
    }
)

CLOUD_MACHINE_TYPES: frozenset[str] = frozenset(
    {"E2_MEDIUM", "E2_HIGHCPU_8", "E2_HIGHCPU_32", "N1_HIGHCPU_8", "N1_HIGHCPU_32"}
)
CANONICAL_HARNESSES: frozenset[str] = frozenset({"claude", "codex", "agy"})
CREDENTIAL_HARNESSES: frozenset[str] = frozenset({"claude", "codex", "agy", "custom"})
CREDENTIAL_MODES: frozenset[str] = frozenset(
    {"api-key", "oauth-token", "auth-bundle", "vertex-adc", "litellm"}
)
SHARD_STATES: frozenset[str] = frozenset({"QUEUED", "RUNNING", "COMPLETE", "FAILED", "TIMEOUT"})
ARTIFACTS_MODES: frozenset[str] = frozenset({"full", "minimal"})
SUITE_LANGUAGES: frozenset[str] = frozenset({"python", "go"})
TRIGGER_REASONS: frozenset[str] = frozenset(
    {"cli_upgrade", "model_config_change", "release", "manual"}
)
HARNESS_TRANSPORTS: frozenset[str] = frozenset({"native", "litellm"})

SWEEP_ID_RE = re.compile(r"^[a-z0-9_-]{8,64}$")
SHARD_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
CLOUD_PROJECT_RE = re.compile(r"^[a-z][a-z0-9-]{1,126}[a-z0-9]$")
CLOUD_BUCKET_RE = re.compile(r"^[a-z0-9._-]{3,63}$")
IMAGE_TAG_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
DISPATCH_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
CLOUD_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{1,255}$")
SUITE_HASH_RE = re.compile(r"^[a-f0-9]{16,64}$")
ENV_VAR_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
CLOUD_REGION_RE = re.compile(r"^[a-z0-9-]{1,64}$")

_FORBIDDEN_ENV_KEYS: frozenset[str] = frozenset(
    {
        CREDENTIAL_ENVELOPE_ENV,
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


class SchemaValidationError(ValueError):
    """Raised when a v1.8.0 Cloud Build payload or identifier fails schema validation."""


def _require_dict(raw: Any, ctx: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise SchemaValidationError(f"{ctx} must be a JSON object")
    for k in raw:
        if not isinstance(k, str):
            raise SchemaValidationError(f"{ctx} keys must be strings")
    return raw


def _reject_extra_keys(raw: dict[str, Any], allowed: frozenset[str], ctx: str) -> None:
    extra = sorted(set(raw.keys()) - allowed)
    if extra:
        raise SchemaValidationError(f"{ctx} contains unsupported keys: {extra}")


def _require_required_keys(raw: dict[str, Any], required: frozenset[str], ctx: str) -> None:
    missing = sorted(required - set(raw.keys()))
    if missing:
        raise SchemaValidationError(f"{ctx} is missing required keys: {missing}")


def _require_str(
    val: Any,
    ctx: str,
    *,
    min_len: int = 1,
    max_len: int | None = None,
    pattern: re.Pattern[str] | None = None,
) -> str:
    if not isinstance(val, str):
        raise SchemaValidationError(f"{ctx} must be a string")
    if "\x00" in val:
        raise SchemaValidationError(f"{ctx} must not contain null bytes")
    if len(val) < min_len:
        raise SchemaValidationError(f"{ctx} length must be >= {min_len}")
    if max_len is not None and len(val) > max_len:
        raise SchemaValidationError(f"{ctx} length must be <= {max_len}")
    if pattern is not None and not pattern.fullmatch(val):
        raise SchemaValidationError(f"{ctx} failed allowlist format validation")
    return val


def _optional_str(
    val: Any,
    ctx: str,
    *,
    min_len: int = 0,
    max_len: int | None = None,
    pattern: re.Pattern[str] | None = None,
) -> str | None:
    if val is None:
        return None
    return _require_str(val, ctx, min_len=min_len, max_len=max_len, pattern=pattern)


def _require_int(
    val: Any,
    ctx: str,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise SchemaValidationError(f"{ctx} must be an integer")
    if minimum is not None and val < minimum:
        raise SchemaValidationError(f"{ctx} must be >= {minimum}")
    if maximum is not None and val > maximum:
        raise SchemaValidationError(f"{ctx} must be <= {maximum}")
    return val


def _require_number(
    val: Any,
    ctx: str,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise SchemaValidationError(f"{ctx} must be a finite number")
    fval = float(val)
    if not math.isfinite(fval):
        raise SchemaValidationError(f"{ctx} must be a finite number")
    if minimum is not None and fval < minimum:
        raise SchemaValidationError(f"{ctx} must be >= {minimum}")
    if maximum is not None and fval > maximum:
        raise SchemaValidationError(f"{ctx} must be <= {maximum}")
    return fval


def _require_datetime_iso(val: Any, ctx: str) -> str:
    s = _require_str(val, ctx, min_len=1, max_len=64)
    try:
        datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SchemaValidationError(f"{ctx} must be a valid ISO-8601 date-time") from exc
    return s


def _validate_safe_rel_path(val: Any, ctx: str, *, max_len: int = 256) -> str:
    s = _require_str(val, ctx, min_len=1, max_len=max_len)
    if s.startswith("/") or "\\" in s:
        raise SchemaValidationError(f"{ctx} must be a relative POSIX path")
    parts = s.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise SchemaValidationError(f"{ctx} contains invalid relative path segments")
    return s


def validate_sweep_id(value: str) -> str:
    return _require_str(value, "sweep_id", min_len=8, max_len=64, pattern=SWEEP_ID_RE)


def validate_shard_id(value: str) -> str:
    return _require_str(value, "shard_id", min_len=1, max_len=128, pattern=SHARD_ID_RE)


def validate_cloud_project(value: str) -> str:
    return _require_str(value, "cloud_project", min_len=3, max_len=128, pattern=CLOUD_PROJECT_RE)


def normalize_bucket_name(raw_bucket: str) -> str:
    if not isinstance(raw_bucket, str):
        raise SchemaValidationError("cloud_bucket must be a string")
    stripped = raw_bucket.strip()
    if stripped.startswith("gs://"):
        stripped = stripped[5:]
    stripped = stripped.rstrip("/")
    return validate_cloud_bucket(stripped)


def validate_cloud_bucket(value: str) -> str:
    s = _require_str(value, "cloud_bucket", min_len=3, max_len=63, pattern=CLOUD_BUCKET_RE)
    if ".." in s or s.startswith(".") or s.endswith("."):
        raise SchemaValidationError("cloud_bucket contains invalid dot sequence")
    return s


def validate_cloud_machine_type(value: str) -> str:
    s = _require_str(value, "cloud_machine_type", min_len=1, max_len=64)
    if s not in CLOUD_MACHINE_TYPES:
        raise SchemaValidationError(
            f"cloud_machine_type must be one of {sorted(CLOUD_MACHINE_TYPES)}"
        )
    return s


def validate_image_tag(value: str) -> str:
    s = _require_str(value, "image_tag", min_len=1, max_len=128, pattern=IMAGE_TAG_RE)
    if s in (".", "..") or s.startswith("-"):
        raise SchemaValidationError("image_tag contains invalid leading characters")
    return s


def validate_dispatch_repo(value: str) -> str:
    s = _require_str(value, "dispatch_repo", min_len=3, max_len=256, pattern=DISPATCH_REPO_RE)
    owner, repo = s.split("/", 1)
    if owner in (".", "..") or repo in (".", ".."):
        raise SchemaValidationError("dispatch_repo contains invalid owner/repo segment")
    return s


def validate_cloud_secret(value: str) -> str:
    return _require_str(value, "cloud_secret", min_len=1, max_len=255, pattern=CLOUD_SECRET_RE)


def scrub_harness_image(image: str, harness: str | None = None) -> str:
    """Strip registry and GCP project/repo prefixes to public format 'harness-<harness>@sha256:<digest>'."""
    raw = image.strip()
    if not raw:
        norm = normalize_canonical_harness(harness) if harness else "custom"
        return f"harness-{norm}"
    leaf = raw.rsplit("/", 1)[-1]
    if "@sha256:" in leaf:
        name_part, digest_part = leaf.split("@", 1)
        base_name = name_part.split(":", 1)[0]
        if base_name.startswith("harness-"):
            return f"{base_name}@{digest_part}"
        norm = normalize_canonical_harness(harness) if harness else "custom"
        return f"harness-{norm}@{digest_part}"
    base_name = leaf.split(":", 1)[0]
    if base_name.startswith("harness-"):
        return base_name
    norm = normalize_canonical_harness(harness) if harness else "custom"
    return f"harness-{norm}"


@dataclass(frozen=True)
class CredentialFile:
    rel_path: str
    content_b64: str
    mode_octal: str = "0600"

    @classmethod
    def from_dict(cls, data: Any) -> CredentialFile:
        raw = _require_dict(data, "CredentialFile")
        _reject_extra_keys(raw, frozenset({"rel_path", "content_b64", "mode_octal"}), "CredentialFile")
        _require_required_keys(raw, frozenset({"rel_path", "content_b64", "mode_octal"}), "CredentialFile")
        rel_path = _require_str(raw["rel_path"], "CredentialFile.rel_path", min_len=1, max_len=128)
        if rel_path not in CREDENTIAL_ALLOWLISTED_REL_PATHS:
            raise SchemaValidationError(
                f"CredentialFile.rel_path {rel_path!r} is not in the strict allowlist"
            )
        content_b64 = _require_str(
            raw["content_b64"], "CredentialFile.content_b64", min_len=1, max_len=65536
        )
        try:
            base64.b64decode(content_b64.encode("ascii"), validate=True)
        except (ValueError, binascii.Error, UnicodeEncodeError) as exc:
            raise SchemaValidationError("CredentialFile.content_b64 must be valid base64") from exc
        mode_octal = _require_str(raw["mode_octal"], "CredentialFile.mode_octal", min_len=4, max_len=4)
        if mode_octal != "0600":
            raise SchemaValidationError("CredentialFile.mode_octal must be '0600'")
        return cls(rel_path=rel_path, content_b64=content_b64, mode_octal=mode_octal)


@dataclass(frozen=True)
class CredentialEnvelope:
    schema_version: str
    harness: str
    mode: str
    env_vars: dict[str, str] = field(default_factory=dict)
    files: list[CredentialFile] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=False)

    @classmethod
    def from_dict(cls, data: Any) -> CredentialEnvelope:
        raw = _require_dict(data, "CredentialEnvelope")
        _reject_extra_keys(
            raw,
            frozenset({"schema_version", "harness", "mode", "env_vars", "files"}),
            "CredentialEnvelope",
        )
        _require_required_keys(raw, frozenset({"schema_version", "harness", "mode"}), "CredentialEnvelope")
        schema_version = _require_str(raw["schema_version"], "CredentialEnvelope.schema_version")
        if schema_version != "1":
            raise SchemaValidationError("CredentialEnvelope.schema_version must be '1'")
        harness = _require_str(raw["harness"], "CredentialEnvelope.harness")
        if harness not in CREDENTIAL_HARNESSES:
            raise SchemaValidationError(
                f"CredentialEnvelope.harness must be one of {sorted(CREDENTIAL_HARNESSES)}"
            )
        mode = _require_str(raw["mode"], "CredentialEnvelope.mode")
        if mode not in CREDENTIAL_MODES:
            raise SchemaValidationError(
                f"CredentialEnvelope.mode must be one of {sorted(CREDENTIAL_MODES)}"
            )

        raw_env = raw.get("env_vars", {})
        env_dict = _require_dict(raw_env, "CredentialEnvelope.env_vars")
        validated_env: dict[str, str] = {}
        for k, v in env_dict.items():
            key = _require_str(k, "CredentialEnvelope.env_vars key", min_len=1, max_len=128, pattern=ENV_VAR_KEY_RE)
            if key in _FORBIDDEN_ENV_KEYS:
                raise SchemaValidationError(f"CredentialEnvelope.env_vars key {key!r} is reserved")
            val = _require_str(v, f"CredentialEnvelope.env_vars[{key}]", min_len=1, max_len=16384)
            validated_env[key] = val

        raw_files = raw.get("files", [])
        if not isinstance(raw_files, list):
            raise SchemaValidationError("CredentialEnvelope.files must be an array")
        if len(raw_files) > 8:
            raise SchemaValidationError("CredentialEnvelope.files must contain at most 8 items")
        validated_files = [CredentialFile.from_dict(item) for item in raw_files]

        return cls(
            schema_version=schema_version,
            harness=harness,
            mode=mode,
            env_vars=validated_env,
            files=validated_files,
        )

    @classmethod
    def from_json(cls, raw_json: str) -> CredentialEnvelope:
        try:
            loaded = json.loads(raw_json)
        except json.JSONDecodeError as exc:
            raise SchemaValidationError("CredentialEnvelope must be valid JSON") from exc
        return cls.from_dict(loaded)


@dataclass(frozen=True)
class ShardStatus:
    sweep_id: str
    shard_id: str
    config_id: str
    harness: str
    state: str
    tasks_total: int
    tasks_completed: int
    tasks_passed: int
    updated_at: str
    cloud_build_id: str | None = None
    harness_image: str | None = None
    harness_version: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=False)

    @classmethod
    def from_dict(cls, data: Any) -> ShardStatus:
        raw = _require_dict(data, "ShardStatus")
        allowed = frozenset(
            {
                "sweep_id",
                "shard_id",
                "config_id",
                "harness",
                "cloud_build_id",
                "state",
                "tasks_total",
                "tasks_completed",
                "tasks_passed",
                "harness_image",
                "harness_version",
                "updated_at",
                "error",
            }
        )
        required = frozenset(
            {
                "sweep_id",
                "shard_id",
                "config_id",
                "harness",
                "state",
                "tasks_total",
                "tasks_completed",
                "tasks_passed",
                "updated_at",
            }
        )
        _reject_extra_keys(raw, allowed, "ShardStatus")
        _require_required_keys(raw, required, "ShardStatus")

        state = _require_str(raw["state"], "ShardStatus.state")
        if state not in SHARD_STATES:
            raise SchemaValidationError(f"ShardStatus.state must be one of {sorted(SHARD_STATES)}")

        return cls(
            sweep_id=validate_sweep_id(_require_str(raw["sweep_id"], "ShardStatus.sweep_id")),
            shard_id=validate_shard_id(_require_str(raw["shard_id"], "ShardStatus.shard_id")),
            config_id=_require_str(raw["config_id"], "ShardStatus.config_id", min_len=1, max_len=128),
            harness=_require_str(raw["harness"], "ShardStatus.harness", min_len=1, max_len=64),
            cloud_build_id=_optional_str(raw.get("cloud_build_id"), "ShardStatus.cloud_build_id", max_len=128),
            state=state,
            tasks_total=_require_int(raw["tasks_total"], "ShardStatus.tasks_total", minimum=1),
            tasks_completed=_require_int(raw["tasks_completed"], "ShardStatus.tasks_completed", minimum=0),
            tasks_passed=_require_int(raw["tasks_passed"], "ShardStatus.tasks_passed", minimum=0),
            harness_image=_optional_str(raw.get("harness_image"), "ShardStatus.harness_image", max_len=256),
            harness_version=_optional_str(raw.get("harness_version"), "ShardStatus.harness_version", max_len=128),
            updated_at=_require_datetime_iso(raw["updated_at"], "ShardStatus.updated_at"),
            error=_optional_str(raw.get("error"), "ShardStatus.error", max_len=512),
        )


@dataclass(frozen=True)
class HarnessVersionMatrix:
    rebuild_harnesses: list[str]
    versions: dict[str, str]
    check_errors: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=False)

    @classmethod
    def from_dict(cls, data: Any) -> HarnessVersionMatrix:
        raw = _require_dict(data, "HarnessVersionMatrix")
        required = frozenset({"rebuild_harnesses", "versions", "check_errors"})
        _reject_extra_keys(raw, required, "HarnessVersionMatrix")
        _require_required_keys(raw, required, "HarnessVersionMatrix")

        raw_rebuild = raw["rebuild_harnesses"]
        if not isinstance(raw_rebuild, list):
            raise SchemaValidationError("HarnessVersionMatrix.rebuild_harnesses must be an array")
        rebuild: list[str] = []
        for idx, item in enumerate(raw_rebuild):
            h = _require_str(item, f"HarnessVersionMatrix.rebuild_harnesses[{idx}]")
            if h not in CANONICAL_HARNESSES:
                raise SchemaValidationError(
                    f"HarnessVersionMatrix.rebuild_harnesses[{idx}] must be one of {sorted(CANONICAL_HARNESSES)}"
                )
            rebuild.append(h)

        raw_versions = _require_dict(raw["versions"], "HarnessVersionMatrix.versions")
        versions = {
            k: _require_str(v, f"HarnessVersionMatrix.versions[{k}]", min_len=1, max_len=64)
            for k, v in raw_versions.items()
        }

        raw_errors = _require_dict(raw["check_errors"], "HarnessVersionMatrix.check_errors")
        check_errors = {
            k: _require_str(v, f"HarnessVersionMatrix.check_errors[{k}]", min_len=0, max_len=256)
            for k, v in raw_errors.items()
        }

        return cls(rebuild_harnesses=rebuild, versions=versions, check_errors=check_errors)


@dataclass(frozen=True)
class ShardManifest:
    schema_version: str
    sweep_id: str
    shard_id: str
    config_id: str
    harness: str
    matrix_entry: dict[str, Any]
    task_ids: list[str]
    gcs_bucket: str
    gcs_prefix: str
    repo_bundle_rel: str
    tasks_archive_rel: str
    cloud_machine_type: str
    harness_image: str
    artifacts_mode: str
    repeats: int
    timeout_s: int
    verify_timeout_s: int
    cloud_image_tag: str | None = None
    litellm_config_rel: str | None = None
    language: str | None = None
    suite_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=False)

    @classmethod
    def from_dict(cls, data: Any) -> ShardManifest:
        raw = _require_dict(data, "ShardManifest")
        required = frozenset(
            {
                "schema_version",
                "sweep_id",
                "shard_id",
                "config_id",
                "harness",
                "matrix_entry",
                "task_ids",
                "gcs_bucket",
                "gcs_prefix",
                "repo_bundle_rel",
                "tasks_archive_rel",
                "cloud_machine_type",
                "harness_image",
                "artifacts_mode",
                "repeats",
                "timeout_s",
                "verify_timeout_s",
            }
        )
        allowed = required | frozenset(
            {"cloud_image_tag", "litellm_config_rel", "language", "suite_id"}
        )
        _reject_extra_keys(raw, allowed, "ShardManifest")
        _require_required_keys(raw, required, "ShardManifest")

        schema_version = _require_str(raw["schema_version"], "ShardManifest.schema_version")
        if schema_version != "1":
            raise SchemaValidationError("ShardManifest.schema_version must be '1'")

        matrix_entry = _require_dict(raw["matrix_entry"], "ShardManifest.matrix_entry")
        raw_tasks = raw["task_ids"]
        if not isinstance(raw_tasks, list) or len(raw_tasks) < 1:
            raise SchemaValidationError("ShardManifest.task_ids must be a non-empty array")
        task_ids = [
            _require_str(t, f"ShardManifest.task_ids[{idx}]", min_len=1, max_len=128)
            for idx, t in enumerate(raw_tasks)
        ]

        artifacts_mode = _require_str(raw["artifacts_mode"], "ShardManifest.artifacts_mode")
        if artifacts_mode not in ARTIFACTS_MODES:
            raise SchemaValidationError(
                f"ShardManifest.artifacts_mode must be one of {sorted(ARTIFACTS_MODES)}"
            )

        cloud_image_tag_raw = raw.get("cloud_image_tag")
        cloud_image_tag = (
            validate_image_tag(_require_str(cloud_image_tag_raw, "ShardManifest.cloud_image_tag"))
            if cloud_image_tag_raw is not None
            else None
        )

        litellm_raw = raw.get("litellm_config_rel")
        litellm_config_rel = (
            _validate_safe_rel_path(litellm_raw, "ShardManifest.litellm_config_rel", max_len=128)
            if litellm_raw is not None
            else None
        )

        language_raw = raw.get("language")
        language: str | None = None
        if language_raw is not None:
            language = _require_str(language_raw, "ShardManifest.language")
            if language not in SUITE_LANGUAGES:
                raise SchemaValidationError(
                    f"ShardManifest.language must be one of {sorted(SUITE_LANGUAGES)}"
                )

        return cls(
            schema_version=schema_version,
            sweep_id=validate_sweep_id(_require_str(raw["sweep_id"], "ShardManifest.sweep_id")),
            shard_id=validate_shard_id(_require_str(raw["shard_id"], "ShardManifest.shard_id")),
            config_id=_require_str(raw["config_id"], "ShardManifest.config_id", min_len=1, max_len=128),
            harness=_require_str(raw["harness"], "ShardManifest.harness", min_len=1, max_len=64),
            matrix_entry=dict(matrix_entry),
            task_ids=task_ids,
            gcs_bucket=validate_cloud_bucket(
                _require_str(raw["gcs_bucket"], "ShardManifest.gcs_bucket")
            ),
            gcs_prefix=_validate_safe_rel_path(raw["gcs_prefix"], "ShardManifest.gcs_prefix", max_len=256),
            repo_bundle_rel=_validate_safe_rel_path(
                raw["repo_bundle_rel"], "ShardManifest.repo_bundle_rel", max_len=256
            ),
            tasks_archive_rel=_validate_safe_rel_path(
                raw["tasks_archive_rel"], "ShardManifest.tasks_archive_rel", max_len=256
            ),
            cloud_machine_type=validate_cloud_machine_type(
                _require_str(raw["cloud_machine_type"], "ShardManifest.cloud_machine_type")
            ),
            harness_image=_require_str(
                raw["harness_image"], "ShardManifest.harness_image", min_len=1, max_len=256
            ),
            artifacts_mode=artifacts_mode,
            repeats=_require_int(raw["repeats"], "ShardManifest.repeats", minimum=1, maximum=100),
            timeout_s=_require_int(raw["timeout_s"], "ShardManifest.timeout_s", minimum=1),
            verify_timeout_s=_require_int(
                raw["verify_timeout_s"], "ShardManifest.verify_timeout_s", minimum=1
            ),
            cloud_image_tag=cloud_image_tag,
            litellm_config_rel=litellm_config_rel,
            language=language,
            suite_id=_optional_str(raw.get("suite_id"), "ShardManifest.suite_id", min_len=1, max_len=64),
        )


@dataclass(frozen=True)
class SuiteSummary:
    language: str
    repo_slug: str
    task_count: int
    suite_hash: str

    @classmethod
    def from_dict(cls, data: Any) -> SuiteSummary:
        raw = _require_dict(data, "SuiteSummary")
        keys = frozenset({"language", "repo_slug", "task_count", "suite_hash"})
        _reject_extra_keys(raw, keys, "SuiteSummary")
        _require_required_keys(raw, keys, "SuiteSummary")
        language = _require_str(raw["language"], "SuiteSummary.language")
        if language not in SUITE_LANGUAGES:
            raise SchemaValidationError(
                f"SuiteSummary.language must be one of {sorted(SUITE_LANGUAGES)}"
            )
        return cls(
            language=language,
            repo_slug=_require_str(raw["repo_slug"], "SuiteSummary.repo_slug", min_len=1, max_len=128),
            task_count=_require_int(raw["task_count"], "SuiteSummary.task_count", minimum=1),
            suite_hash=_require_str(
                raw["suite_hash"], "SuiteSummary.suite_hash", min_len=16, max_len=64, pattern=SUITE_HASH_RE
            ),
        )


@dataclass(frozen=True)
class FinalizerManifest:
    schema_version: str
    sweep_id: str
    cloud_project: str
    cloud_region: str
    gcs_bucket: str
    gcs_prefix: str
    worker_build_ids: list[str]
    shard_ids: list[str]
    suites: list[SuiteSummary]
    trigger_reason: str
    swe_ai_bench_version: str
    dispatch_repo: str
    poll_interval_s: int
    poll_timeout_s: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=False)

    @classmethod
    def from_dict(cls, data: Any) -> FinalizerManifest:
        raw = _require_dict(data, "FinalizerManifest")
        required = frozenset(
            {
                "schema_version",
                "sweep_id",
                "cloud_project",
                "cloud_region",
                "gcs_bucket",
                "gcs_prefix",
                "worker_build_ids",
                "shard_ids",
                "suites",
                "trigger_reason",
                "swe_ai_bench_version",
                "dispatch_repo",
                "poll_interval_s",
                "poll_timeout_s",
            }
        )
        _reject_extra_keys(raw, required, "FinalizerManifest")
        _require_required_keys(raw, required, "FinalizerManifest")

        schema_version = _require_str(raw["schema_version"], "FinalizerManifest.schema_version")
        if schema_version != "1":
            raise SchemaValidationError("FinalizerManifest.schema_version must be '1'")

        raw_builds = raw["worker_build_ids"]
        if not isinstance(raw_builds, list) or len(raw_builds) < 1:
            raise SchemaValidationError("FinalizerManifest.worker_build_ids must be a non-empty array")
        worker_build_ids = [
            _require_str(b, f"FinalizerManifest.worker_build_ids[{idx}]", min_len=1, max_len=128)
            for idx, b in enumerate(raw_builds)
        ]

        raw_shards = raw["shard_ids"]
        if not isinstance(raw_shards, list) or len(raw_shards) < 1:
            raise SchemaValidationError("FinalizerManifest.shard_ids must be a non-empty array")
        shard_ids = [
            validate_shard_id(
                _require_str(s, f"FinalizerManifest.shard_ids[{idx}]", min_len=1, max_len=128)
            )
            for idx, s in enumerate(raw_shards)
        ]

        raw_suites = raw["suites"]
        if not isinstance(raw_suites, list) or len(raw_suites) < 1:
            raise SchemaValidationError("FinalizerManifest.suites must be a non-empty array")
        suites = [SuiteSummary.from_dict(item) for item in raw_suites]

        trigger_reason = _require_str(raw["trigger_reason"], "FinalizerManifest.trigger_reason")
        if trigger_reason not in TRIGGER_REASONS:
            raise SchemaValidationError(
                f"FinalizerManifest.trigger_reason must be one of {sorted(TRIGGER_REASONS)}"
            )

        return cls(
            schema_version=schema_version,
            sweep_id=validate_sweep_id(_require_str(raw["sweep_id"], "FinalizerManifest.sweep_id")),
            cloud_project=validate_cloud_project(
                _require_str(raw["cloud_project"], "FinalizerManifest.cloud_project")
            ),
            cloud_region=_require_str(
                raw["cloud_region"], "FinalizerManifest.cloud_region", min_len=1, max_len=64, pattern=CLOUD_REGION_RE
            ),
            gcs_bucket=validate_cloud_bucket(
                _require_str(raw["gcs_bucket"], "FinalizerManifest.gcs_bucket")
            ),
            gcs_prefix=_validate_safe_rel_path(
                raw["gcs_prefix"], "FinalizerManifest.gcs_prefix", max_len=256
            ),
            worker_build_ids=worker_build_ids,
            shard_ids=shard_ids,
            suites=suites,
            trigger_reason=trigger_reason,
            swe_ai_bench_version=_require_str(
                raw["swe_ai_bench_version"], "FinalizerManifest.swe_ai_bench_version", min_len=1, max_len=64
            ),
            dispatch_repo=validate_dispatch_repo(
                _require_str(raw["dispatch_repo"], "FinalizerManifest.dispatch_repo")
            ),
            poll_interval_s=_require_int(
                raw["poll_interval_s"], "FinalizerManifest.poll_interval_s", minimum=5, maximum=300
            ),
            poll_timeout_s=_require_int(
                raw["poll_timeout_s"], "FinalizerManifest.poll_timeout_s", minimum=60, maximum=43200
            ),
        )


@dataclass(frozen=True)
class LeaderboardEntry:
    language: str
    harness: str
    harness_transport: str
    model: str
    config_id: str
    harness_version: str
    harness_image: str
    tasks_passed: int
    tasks_total: int
    pass_at_1: float
    avg_cost_usd: float
    cprt_usd: float | None
    avg_turns: float
    median_latency_s: float
    failure_counts: dict[str, int]

    @classmethod
    def from_dict(cls, data: Any) -> LeaderboardEntry:
        raw = _require_dict(data, "LeaderboardEntry")
        required = frozenset(
            {
                "language",
                "harness",
                "harness_transport",
                "model",
                "config_id",
                "harness_version",
                "harness_image",
                "tasks_passed",
                "tasks_total",
                "pass_at_1",
                "avg_cost_usd",
                "cprt_usd",
                "avg_turns",
                "median_latency_s",
                "failure_counts",
            }
        )
        _reject_extra_keys(raw, required, "LeaderboardEntry")
        _require_required_keys(raw, required, "LeaderboardEntry")

        language = _require_str(raw["language"], "LeaderboardEntry.language")
        if language not in SUITE_LANGUAGES:
            raise SchemaValidationError(
                f"LeaderboardEntry.language must be one of {sorted(SUITE_LANGUAGES)}"
            )
        harness = _require_str(raw["harness"], "LeaderboardEntry.harness")
        if harness not in CREDENTIAL_HARNESSES:
            raise SchemaValidationError(
                f"LeaderboardEntry.harness must be one of {sorted(CREDENTIAL_HARNESSES)}"
            )
        transport = _require_str(raw["harness_transport"], "LeaderboardEntry.harness_transport")
        if transport not in HARNESS_TRANSPORTS:
            raise SchemaValidationError(
                f"LeaderboardEntry.harness_transport must be one of {sorted(HARNESS_TRANSPORTS)}"
            )

        cprt_raw = raw["cprt_usd"]
        cprt_usd = (
            _require_number(cprt_raw, "LeaderboardEntry.cprt_usd", minimum=0.0)
            if cprt_raw is not None
            else None
        )

        fc_raw = _require_dict(raw["failure_counts"], "LeaderboardEntry.failure_counts")
        failure_counts = {
            k: _require_int(v, f"LeaderboardEntry.failure_counts[{k}]", minimum=0)
            for k, v in fc_raw.items()
        }

        return cls(
            language=language,
            harness=harness,
            harness_transport=transport,
            model=_require_str(raw["model"], "LeaderboardEntry.model", min_len=1, max_len=128),
            config_id=_require_str(raw["config_id"], "LeaderboardEntry.config_id", min_len=1, max_len=128),
            harness_version=_require_str(
                raw["harness_version"], "LeaderboardEntry.harness_version", min_len=1, max_len=64
            ),
            harness_image=_require_str(
                raw["harness_image"], "LeaderboardEntry.harness_image", min_len=1, max_len=256
            ),
            tasks_passed=_require_int(raw["tasks_passed"], "LeaderboardEntry.tasks_passed", minimum=0),
            tasks_total=_require_int(raw["tasks_total"], "LeaderboardEntry.tasks_total", minimum=1),
            pass_at_1=_require_number(
                raw["pass_at_1"], "LeaderboardEntry.pass_at_1", minimum=0.0, maximum=100.0
            ),
            avg_cost_usd=_require_number(raw["avg_cost_usd"], "LeaderboardEntry.avg_cost_usd", minimum=0.0),
            cprt_usd=cprt_usd,
            avg_turns=_require_number(raw["avg_turns"], "LeaderboardEntry.avg_turns", minimum=0.0),
            median_latency_s=_require_number(
                raw["median_latency_s"], "LeaderboardEntry.median_latency_s", minimum=0.0
            ),
            failure_counts=failure_counts,
        )


@dataclass(frozen=True)
class LeaderboardSnapshot:
    schema_version: str
    sweep_id: str
    created_at: str
    trigger_reason: str
    swe_ai_bench_version: str
    harness_versions: dict[str, str]
    suites: list[SuiteSummary]
    entries: list[LeaderboardEntry]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=False)

    @classmethod
    def from_dict(cls, data: Any) -> LeaderboardSnapshot:
        raw = _require_dict(data, "LeaderboardSnapshot")
        required = frozenset(
            {
                "schema_version",
                "sweep_id",
                "created_at",
                "trigger_reason",
                "swe_ai_bench_version",
                "harness_versions",
                "suites",
                "entries",
            }
        )
        _reject_extra_keys(raw, required, "LeaderboardSnapshot")
        _require_required_keys(raw, required, "LeaderboardSnapshot")

        schema_version = _require_str(raw["schema_version"], "LeaderboardSnapshot.schema_version")
        if schema_version != "1":
            raise SchemaValidationError("LeaderboardSnapshot.schema_version must be '1'")

        trigger_reason = _require_str(raw["trigger_reason"], "LeaderboardSnapshot.trigger_reason")
        if trigger_reason not in TRIGGER_REASONS:
            raise SchemaValidationError(
                f"LeaderboardSnapshot.trigger_reason must be one of {sorted(TRIGGER_REASONS)}"
            )

        hv_raw = _require_dict(raw["harness_versions"], "LeaderboardSnapshot.harness_versions")
        harness_versions = {
            k: _require_str(v, f"LeaderboardSnapshot.harness_versions[{k}]", min_len=1, max_len=64)
            for k, v in hv_raw.items()
        }

        raw_suites = raw["suites"]
        if not isinstance(raw_suites, list) or len(raw_suites) < 1:
            raise SchemaValidationError("LeaderboardSnapshot.suites must be a non-empty array")
        suites = [SuiteSummary.from_dict(item) for item in raw_suites]

        raw_entries = raw["entries"]
        if not isinstance(raw_entries, list) or len(raw_entries) < 1:
            raise SchemaValidationError("LeaderboardSnapshot.entries must be a non-empty array")
        entries = [LeaderboardEntry.from_dict(item) for item in raw_entries]

        return cls(
            schema_version=schema_version,
            sweep_id=validate_sweep_id(_require_str(raw["sweep_id"], "LeaderboardSnapshot.sweep_id")),
            created_at=_require_datetime_iso(raw["created_at"], "LeaderboardSnapshot.created_at"),
            trigger_reason=trigger_reason,
            swe_ai_bench_version=_require_str(
                raw["swe_ai_bench_version"], "LeaderboardSnapshot.swe_ai_bench_version", min_len=1, max_len=64
            ),
            harness_versions=harness_versions,
            suites=suites,
            entries=entries,
        )


def _ensure_non_symlink_dir(path_obj: Path, *, mode: int = 0o700) -> None:
    if os.path.lexists(path_obj):
        if os.path.islink(path_obj):
            raise SchemaValidationError(f"Refusing symlink directory: {path_obj}")
        if not path_obj.is_dir():
            raise SchemaValidationError(f"Expected directory at {path_obj}")
    else:
        path_obj.mkdir(parents=True, exist_ok=True)
    os.chmod(path_obj, mode)
    if os.path.islink(path_obj):
        raise SchemaValidationError(f"Refusing symlink directory: {path_obj}")


def _write_non_symlink_secret_file(creds_root: Path, rel_path: str, data: bytes) -> Path:
    if rel_path not in CREDENTIAL_ALLOWLISTED_REL_PATHS:
        raise SchemaValidationError(f"Credential file rel_path {rel_path!r} is not allowlisted")
    parts = rel_path.split("/")
    cur = creds_root
    for part in parts[:-1]:
        cur = cur / part
        _ensure_non_symlink_dir(cur, mode=0o700)

    dst = cur / parts[-1]
    if os.path.lexists(dst):
        if os.path.islink(dst):
            raise SchemaValidationError(f"Refusing symlink target file: {dst}")
        st = os.lstat(dst)
        if not stat.S_ISREG(st.st_mode):
            raise SchemaValidationError(f"Refusing non-regular target file: {dst}")

    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(dst, flags, 0o600)
    try:
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
    finally:
        os.close(fd)
    os.chmod(dst, 0o600)
    return dst


def materialize_credential_envelope(
    raw_json: str,
    creds_dir: Path | None = None,
) -> tuple[CredentialEnvelope, list[str]]:
    """Validate CredentialEnvelope JSON, write allowlisted 0600 files, and return POSIX shell export/unset lines."""
    envelope = CredentialEnvelope.from_json(raw_json)
    root = creds_dir if creds_dir is not None else Path(os.environ.get("HOME") or DEFAULT_CREDS_DIR)
    _ensure_non_symlink_dir(root, mode=0o700)

    for cred_file in envelope.files:
        raw_bytes = base64.b64decode(cred_file.content_b64.encode("ascii"), validate=True)
        _write_non_symlink_secret_file(root, cred_file.rel_path, raw_bytes)

    shell_lines: list[str] = []
    for key in sorted(envelope.env_vars):
        shell_lines.append(f"export {key}={shlex.quote(envelope.env_vars[key])}")
    shell_lines.append(f"export SWE_AI_BENCH_CREDENTIAL_MODE={shlex.quote(envelope.mode)}")
    shell_lines.append(f"export SWE_AI_BENCH_CREDENTIAL_HARNESS={shlex.quote(envelope.harness)}")
    if envelope.harness == "claude" and envelope.mode == "oauth-token":
        shell_lines.append("unset ANTHROPIC_API_KEY")
    shell_lines.append(f"unset {CREDENTIAL_ENVELOPE_ENV}")
    return envelope, shell_lines


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m swe_ai_bench.cloud_schemas",
        description="CredentialEnvelope materialization helper for Cloud Build containers.",
    )
    parser.add_argument(
        "--materialize-env",
        action="store_true",
        help="Read SWE_AI_BENCH_CREDENTIAL_ENVELOPE_JSON, materialize files, and print shell export/unset lines.",
    )
    parser.add_argument(
        "--creds-dir",
        default=None,
        help="Override target credentials directory (defaults to $HOME or /dev/shm/swe-ai-bench-creds).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_cli_parser()
    args = parser.parse_args(argv)
    if not args.materialize_env:
        parser.print_help(sys.stderr)
        return 2

    raw_json = os.environ.get(CREDENTIAL_ENVELOPE_ENV, "")
    if not raw_json.strip():
        return 0

    target_dir = Path(args.creds_dir) if args.creds_dir else None
    try:
        _, shell_lines = materialize_credential_envelope(raw_json, creds_dir=target_dir)
    except (SchemaValidationError, OSError, ValueError) as exc:
        print(f"Credential materialization failed: {type(exc).__name__}", file=sys.stderr)
        return 2

    if shell_lines:
        sys.stdout.write("\n".join(shell_lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
