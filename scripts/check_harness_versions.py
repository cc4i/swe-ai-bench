#!/usr/bin/env python3
"""Check upstream harness CLI versions against Artifact Registry OCI labels (stdlib only)."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from typing import Any, Callable
import urllib.parse
import urllib.request

HTTP_TIMEOUT_S = 60
CANONICAL_HARNESSES = ("claude", "codex", "agy")

NPM_ENDPOINTS = {
    "claude": "https://registry.npmjs.org/@anthropic-ai/claude-code/latest",
    "codex": "https://registry.npmjs.org/@openai/codex/latest",
}
DEFAULT_AGY_VERSION_URL = "https://antigravity.google/cli/install.sh"
AGY_MANIFEST_HOSTS = frozenset(
    {
        "antigravity.google",
        "antigravity-cli-auto-updater-974169037036.us-central1.run.app",
    }
)
_ALLOWED_HTTP_HOSTS = frozenset({"registry.npmjs.org"}) | AGY_MANIFEST_HOSTS

_SEMVER_RE = re.compile(r"\b(?:VERSION|AGY_VERSION)\s*=\s*['\"]?v?([0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9._-]+)?)['\"]?")
_DOWNLOAD_BASE_URL_RE = re.compile(r"""\bDOWNLOAD_BASE_URL\s*=\s*['"](https://[^'"]+)['"]""")
_FALLBACK_VER_RE = re.compile(r"\bv?([0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9._-]+)?)\b")
_VERSION_RE = re.compile(r"^[0-9A-Za-z._+-]{1,64}$")
_DIGEST_RE = re.compile(r"^sha256:[a-f0-9]{64}$")
_IMAGE_URI_RE = re.compile(r"^[A-Za-z0-9._:/@-]+$")
_AR_HOST_RE = re.compile(r"^(?:[a-z0-9-]+-)?docker\.pkg\.dev$")


def validate_agy_version_url(url: str) -> str:
    """Ensure AGY_VERSION_URL stays strictly constrained to https://antigravity.google/..."""
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme != "https" or parsed.hostname != "antigravity.google" or not parsed.path.startswith("/"):
        raise ValueError(f"Disallowed AGY_VERSION_URL (must be https://antigravity.google/...): {url!r}")
    return url.strip()


def _validate_agy_manifest_base_url(url: str) -> str:
    """Ensure resolved agy manifest DOWNLOAD_BASE_URL stays within allowlisted hosts."""
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme != "https" or parsed.hostname not in AGY_MANIFEST_HOSTS:
        raise ValueError(f"Disallowed AGY DOWNLOAD_BASE_URL host: {url!r}")
    return url.strip()


def _http_get(url: str) -> bytes:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in _ALLOWED_HTTP_HOSTS:
        raise ValueError(f"Refusing non-allowlisted upstream URL: {url}")
    req = urllib.request.Request(url, headers={"Accept": "application/json, text/plain, */*"}, method="GET")
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:  # noqa: S310 (allowlisted https endpoints)
        return bytes(resp.read())


def _validate_cli_version(ver: str) -> str:
    cleaned = ver.strip()
    if not _VERSION_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid harness CLI version string: {ver!r}")
    return cleaned


def _parse_npm_version(raw: bytes) -> str:
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict) or not isinstance(payload.get("version"), str):
        raise ValueError("Missing npm version field")
    return _validate_cli_version(payload["version"])


def _parse_agy_version(raw: bytes, *, fetch: Callable[[str], bytes] | None = None) -> str:
    text = raw.decode("utf-8", errors="replace").strip()
    if text.startswith("{"):
        payload = json.loads(text)
        if isinstance(payload, dict) and isinstance(payload.get("version"), str):
            return _validate_cli_version(payload["version"])
    match = _SEMVER_RE.search(text)
    if match:
        return _validate_cli_version(match.group(1))
    base_match = _DOWNLOAD_BASE_URL_RE.search(text)
    if base_match and fetch is not None:
        base_url = _validate_agy_manifest_base_url(base_match.group(1))
        manifest_url = f"{base_url.rstrip('/')}/manifests/linux_amd64.json"
        manifest_raw = fetch(manifest_url)
        manifest_payload = json.loads(manifest_raw.decode("utf-8", errors="replace"))
        if isinstance(manifest_payload, dict) and isinstance(manifest_payload.get("version"), str):
            return _validate_cli_version(manifest_payload["version"])
    fallback = _FALLBACK_VER_RE.search(text)
    if fallback:
        return _validate_cli_version(fallback.group(1))
    raise ValueError("Unable to extract agy version from installer payload")


def extract_oci_version(payload: object) -> str | None:
    """Extract org.opencontainers.image.version from gcloud artifacts docker images describe JSON."""
    if not isinstance(payload, dict):
        return None
    candidates: list[object] = [
        payload.get("labels"),
        (payload.get("image_summary") or {}).get("labels") if isinstance(payload.get("image_summary"), dict) else None,
        (payload.get("docker_version") or {}).get("labels") if isinstance(payload.get("docker_version"), dict) else None,
        (payload.get("config") or {}).get("Labels") if isinstance(payload.get("config"), dict) else None,
        (payload.get("Config") or {}).get("Labels") if isinstance(payload.get("Config"), dict) else None,
    ]
    for labels in candidates:
        if isinstance(labels, dict):
            val = labels.get("org.opencontainers.image.version") or labels.get("swe_ai_bench.harness_version")
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _http_get_with_headers(url: str, headers: dict[str, str]) -> bytes:
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname or ""
    if parsed.scheme != "https" or not _AR_HOST_RE.fullmatch(host):
        raise ValueError(f"Refusing non-Artifact-Registry URL: {url}")
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:  # noqa: S310 (allowlisted AR host)
        return bytes(resp.read())


def _parse_ar_image_uri(image_uri: str) -> tuple[str, str, str]:
    cleaned = image_uri.strip()
    if not _IMAGE_URI_RE.match(cleaned) or ".." in cleaned or "/" not in cleaned:
        raise ValueError(f"Invalid Artifact Registry image URI: {image_uri!r}")
    host, rest = cleaned.split("/", 1)
    if not _AR_HOST_RE.fullmatch(host) or not rest or "/" not in rest:
        raise ValueError(f"Invalid or disallowed Artifact Registry URI: {image_uri!r}")
    if "@" in rest:
        repo_path, ref = rest.split("@", 1)
    elif ":" in rest.rsplit("/", 1)[-1]:
        prefix, leaf = rest.rsplit("/", 1)
        img_name, ref = leaf.split(":", 1)
        repo_path = f"{prefix}/{img_name}"
    else:
        repo_path, ref = rest, "latest"
    if not repo_path or not ref:
        raise ValueError(f"Invalid Artifact Registry image URI: {image_uri!r}")
    return host, repo_path, ref


def _fetch_ar_oci_config(
    image_uri: str,
    *,
    token: str | None = None,
    http_get: Callable[[str, dict[str, str]], bytes] | None = None,
) -> dict[str, Any] | None:
    """Fetch OCI image config JSON via Artifact Registry HTTP v2 API."""
    host, repo_path, ref = _parse_ar_image_uri(image_uri)
    if token is None:
        tok_res = subprocess.run(
            ["gcloud", "auth", "print-access-token"],
            capture_output=True,
            text=True,
            check=False,
            timeout=HTTP_TIMEOUT_S,
        )
        if tok_res.returncode != 0 or not tok_res.stdout.strip():
            return None
        token = tok_res.stdout.strip()

    get_fn = http_get or _http_get_with_headers
    auth_hdr = {"Authorization": f"Bearer {token}"}
    accept_manifest = (
        "application/vnd.oci.image.manifest.v1+json, "
        "application/vnd.docker.distribution.manifest.v2+json, "
        "application/vnd.oci.image.index.v1+json, "
        "application/vnd.docker.distribution.manifest.list.v2+json"
    )
    manifest_raw = get_fn(
        f"https://{host}/v2/{repo_path}/manifests/{ref}",
        {**auth_hdr, "Accept": accept_manifest},
    )
    manifest = json.loads(manifest_raw.decode("utf-8"))
    if isinstance(manifest, dict) and isinstance(manifest.get("manifests"), list) and manifest["manifests"]:
        entries = [
            m
            for m in manifest["manifests"]
            if isinstance(m, dict) and isinstance(m.get("digest"), str) and _DIGEST_RE.fullmatch(m["digest"])
        ]
        selected = next(
            (
                m
                for m in entries
                if isinstance(m.get("platform"), dict)
                and m["platform"].get("os") == "linux"
                and m["platform"].get("architecture") == "amd64"
            ),
            entries[0] if entries else None,
        )
        if selected is None:
            return None
        sel_digest = selected["digest"]
        if not _DIGEST_RE.fullmatch(sel_digest):
            return None
        manifest_raw = get_fn(
            f"https://{host}/v2/{repo_path}/manifests/{sel_digest}",
            {**auth_hdr, "Accept": "application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json"},
        )
        manifest = json.loads(manifest_raw.decode("utf-8"))

    if not isinstance(manifest, dict):
        return None
    cfg_obj = manifest.get("config")
    cfg_digest = cfg_obj.get("digest") if isinstance(cfg_obj, dict) else None
    if not isinstance(cfg_digest, str) or not _DIGEST_RE.fullmatch(cfg_digest):
        return None

    blob_raw = get_fn(f"https://{host}/v2/{repo_path}/blobs/{cfg_digest}", auth_hdr)
    blob_payload = json.loads(blob_raw.decode("utf-8"))
    return blob_payload if isinstance(blob_payload, dict) else None


def describe_ar_oci_version(image_uri: str) -> str | None:
    """Query Artifact Registry for the current :latest OCI image version label."""
    if not _IMAGE_URI_RE.match(image_uri):
        raise ValueError(f"Invalid Artifact Registry image URI: {image_uri!r}")
    try:
        cfg_payload = _fetch_ar_oci_config(image_uri)
        if cfg_payload is not None:
            ver = extract_oci_version(cfg_payload)
            if ver:
                return ver
    except ValueError:
        raise
    except Exception:
        pass

    res = subprocess.run(
        ["gcloud", "artifacts", "docker", "images", "describe", image_uri, "--format=json"],
        capture_output=True,
        text=True,
        check=False,
        timeout=HTTP_TIMEOUT_S,
    )
    if res.returncode != 0:
        return None
    try:
        payload = json.loads(res.stdout)
    except json.JSONDecodeError:
        return None
    return extract_oci_version(payload)


def resolve_upstream_version(
    harness: str,
    *,
    fetch: Callable[[str], bytes],
    agy_url: str,
) -> str:
    if harness in NPM_ENDPOINTS:
        return _parse_npm_version(fetch(NPM_ENDPOINTS[harness]))
    if harness == "agy":
        validated_url = validate_agy_version_url(agy_url)
        return _parse_agy_version(fetch(validated_url), fetch=fetch)
    raise ValueError(f"Unsupported harness: {harness}")


def check_versions(
    *,
    registry: str | None = None,
    harnesses: tuple[str, ...] = CANONICAL_HARNESSES,
    force: bool = False,
    dry_run: bool = False,
    agy_version_url: str | None = None,
    fetch: Callable[[str], bytes] | None = None,
    describe_oci_version: Callable[[str], str | None] | None = None,
) -> dict[str, Any]:
    fetch_fn = fetch or _http_get
    describe_fn = describe_oci_version or describe_ar_oci_version
    agy_url = agy_version_url or os.environ.get("AGY_VERSION_URL", "") or DEFAULT_AGY_VERSION_URL

    versions: dict[str, str] = {}
    check_errors: dict[str, str] = {}
    rebuild_harnesses: list[str] = []

    for harness in harnesses:
        if harness not in CANONICAL_HARNESSES:
            check_errors[harness] = "check_failed"
            continue
        try:
            upstream_ver = resolve_upstream_version(harness, fetch=fetch_fn, agy_url=agy_url)
        except Exception as exc:  # noqa: BLE001 (isolated per-harness failure boundary)
            print(f"check-harness-versions: {harness} failed: {type(exc).__name__}", file=sys.stderr)
            check_errors[harness] = "check_failed"
            continue

        versions[harness] = upstream_ver
        if force:
            rebuild_harnesses.append(harness)
            continue
        if registry:
            image_uri = f"{registry.rstrip('/')}/harness-{harness}:latest"
            current_ver = describe_fn(image_uri)
            if current_ver != upstream_ver:
                rebuild_harnesses.append(harness)
        elif not dry_run:
            rebuild_harnesses.append(harness)

    return {
        "rebuild_harnesses": rebuild_harnesses,
        "versions": versions,
        "check_errors": check_errors,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--registry", default=os.environ.get("GCP_ARTIFACT_REGISTRY", "").strip() or None)
    ap.add_argument("--harnesses", default="claude,codex,agy")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--github-output", default=None)
    args = ap.parse_args(argv)

    selected = tuple(h.strip() for h in args.harnesses.split(",") if h.strip())
    matrix = check_versions(
        registry=args.registry,
        harnesses=selected,
        force=args.force,
        dry_run=args.dry_run,
    )
    sys.stdout.write(json.dumps(matrix, indent=2) + "\n")

    if args.github_output:
        rebuilds = set(matrix["rebuild_harnesses"])
        lines = [
            f"rebuild_harnesses={json.dumps(matrix['rebuild_harnesses'])}",
            f"rebuild_claude={'true' if 'claude' in rebuilds else 'false'}",
            f"rebuild_codex={'true' if 'codex' in rebuilds else 'false'}",
            f"rebuild_agy={'true' if 'agy' in rebuilds else 'false'}",
            f"claude_version={matrix['versions'].get('claude', '')}",
            f"codex_version={matrix['versions'].get('codex', '')}",
            f"agy_version={matrix['versions'].get('agy', '')}",
        ]
        with open(args.github_output, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
