"""Pure-stdlib GCE Metadata ADC, GCS JSON API, Cloud Build, and GitHub dispatch clients."""

from __future__ import annotations

from collections.abc import Callable
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Any, Protocol
import urllib.error
import urllib.parse
import urllib.request

from swe_ai_bench.cloud_schemas import (
    CLOUD_REGION_RE,
    SchemaValidationError,
    validate_cloud_bucket,
    validate_cloud_project,
    validate_dispatch_repo,
)

METADATA_TOKEN_URL = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
)
GCS_API_BASE = "https://storage.googleapis.com"
CLOUDBUILD_API_BASE = "https://cloudbuild.googleapis.com"
GITHUB_API_BASE = "https://api.github.com"

DEFAULT_HTTP_TIMEOUT_S = 60.0
MAX_HTTP_RETRIES = 2
_TRANSIENT_HTTP_STATUSES: frozenset[int] = frozenset({429, 500, 502, 503, 504})
_BUILD_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

_SEC11_ALLOWED_ENDPOINTS: frozenset[tuple[str, str]] = frozenset(
    {
        ("http", "metadata.google.internal"),
        ("https", "storage.googleapis.com"),
        ("https", "cloudbuild.googleapis.com"),
        ("https", "api.github.com"),
    }
)


class TokenProvider(Protocol):
    """Protocol for GCP OAuth2 bearer token providers."""

    def get_token(self) -> str: ...


class CloudApiError(RuntimeError):
    """Raised when an HTTP call to GCE metadata, GCS, Cloud Build, or GitHub fails."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def validate_allowlisted_url(url: str) -> str:
    """Enforce SEC-11 strict scheme and host allowlist before opening any HTTP connection."""
    if not isinstance(url, str) or not url or any(c.isspace() or ord(c) < 32 for c in url):
        raise ValueError("URL must be a non-empty single-line string")
    parsed = urllib.parse.urlsplit(url)
    if parsed.username or parsed.password:
        raise ValueError("URL must not embed userinfo credentials")
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    if (scheme, netloc) not in _SEC11_ALLOWED_ENDPOINTS:
        raise ValueError(f"URL endpoint ({scheme}://{netloc}) violates SEC-11 host allowlist")
    return url


def _validate_object_name(object_name: str) -> str:
    if not isinstance(object_name, str) or "\x00" in object_name:
        raise SchemaValidationError("GCS object_name must be a valid string")
    cleaned = object_name.lstrip("/")
    if not cleaned:
        raise SchemaValidationError("GCS object_name must not be empty")
    if any(part == ".." for part in cleaned.split("/")):
        raise SchemaValidationError("GCS object_name must not contain '..' path segments")
    return cleaned


def _clamp_retries(retries: int) -> int:
    if retries < 0:
        return 0
    return min(retries, MAX_HTTP_RETRIES)


def _execute_http_request(
    *,
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT_S,
    retries: int = MAX_HTTP_RETRIES,
    retry_backoff_s: float = 0.5,
    urlopen_fn: Callable[..., Any] | None = None,
) -> tuple[int, bytes]:
    validate_allowlisted_url(url)
    bounded_retries = _clamp_retries(retries)
    effective_timeout = float(timeout) if timeout > 0 else DEFAULT_HTTP_TIMEOUT_S
    opener = urlopen_fn if urlopen_fn is not None else urllib.request.urlopen

    last_exc: Exception | None = None
    for attempt in range(bounded_retries + 1):
        req = urllib.request.Request(
            url,
            data=body,
            headers=dict(headers or {}),
            method=method,
        )
        try:
            with opener(req, timeout=effective_timeout) as resp:
                status = int(getattr(resp, "status", 200))
                payload = resp.read()
                return status, payload
        except urllib.error.HTTPError as exc:
            err_body = b""
            try:
                err_body = exc.read()
            except OSError:
                pass
            finally:
                try:
                    exc.close()
                except OSError:
                    pass
            code = int(exc.code)
            snippet = err_body.decode("utf-8", errors="replace")[:256]
            last_exc = CloudApiError(
                f"{method} {urllib.parse.urlsplit(url).netloc} failed with HTTP {code}: {snippet}",
                status_code=code,
            )
            if code in _TRANSIENT_HTTP_STATUSES and attempt < bounded_retries:
                if retry_backoff_s > 0:
                    time.sleep(retry_backoff_s * (2**attempt))
                continue
            raise last_exc from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_exc = CloudApiError(
                f"{method} {urllib.parse.urlsplit(url).netloc} transport error: {exc}"
            )
            if attempt < bounded_retries:
                if retry_backoff_s > 0:
                    time.sleep(retry_backoff_s * (2**attempt))
                continue
            raise last_exc from exc

    assert last_exc is not None
    raise last_exc


class GceMetadataTokenProvider:
    """Thread-safe GCE Metadata Server ADC bearer token provider with expiry caching."""

    def __init__(
        self,
        *,
        token_url: str = METADATA_TOKEN_URL,
        timeout: float = DEFAULT_HTTP_TIMEOUT_S,
        retries: int = MAX_HTTP_RETRIES,
        retry_backoff_s: float = 0.5,
        refresh_margin_s: float = 60.0,
        urlopen_fn: Callable[..., Any] | None = None,
        monotonic_fn: Callable[[], float] | None = None,
    ) -> None:
        self._token_url = validate_allowlisted_url(token_url)
        self._timeout = timeout
        self._retries = _clamp_retries(retries)
        self._retry_backoff_s = retry_backoff_s
        self._refresh_margin_s = max(0.0, float(refresh_margin_s))
        self._urlopen_fn = urlopen_fn
        self._monotonic_fn = monotonic_fn if monotonic_fn is not None else time.monotonic
        self._lock = threading.Lock()
        self._cached_token: str | None = None
        self._expires_at: float = 0.0

    def invalidate(self) -> None:
        with self._lock:
            self._cached_token = None
            self._expires_at = 0.0

    def get_token(self) -> str:
        with self._lock:
            now = self._monotonic_fn()
            if (
                self._cached_token is not None
                and now < (self._expires_at - self._refresh_margin_s)
            ):
                return self._cached_token

            _, raw_bytes = _execute_http_request(
                method="GET",
                url=self._token_url,
                headers={"Metadata-Flavor": "Google"},
                timeout=self._timeout,
                retries=self._retries,
                retry_backoff_s=self._retry_backoff_s,
                urlopen_fn=self._urlopen_fn,
            )
            try:
                data = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise CloudApiError("Metadata server returned invalid JSON token payload") from exc
            if not isinstance(data, dict) or not isinstance(data.get("access_token"), str):
                raise CloudApiError("Metadata server response missing access_token")
            token = data["access_token"].strip()
            if not token:
                raise CloudApiError("Metadata server returned empty access_token")
            expires_in = float(data.get("expires_in", 300) or 300)
            self._cached_token = token
            self._expires_at = self._monotonic_fn() + max(0.0, expires_in)
            return token


class _AuthorizedGoogleClient:
    """Shared base for bearer-authenticated Google JSON API calls."""

    def __init__(
        self,
        *,
        token_provider: TokenProvider | None = None,
        timeout: float = DEFAULT_HTTP_TIMEOUT_S,
        retries: int = MAX_HTTP_RETRIES,
        retry_backoff_s: float = 0.5,
        urlopen_fn: Callable[..., Any] | None = None,
    ) -> None:
        self._token_provider: TokenProvider = (
            token_provider
            if token_provider is not None
            else GceMetadataTokenProvider(
                timeout=timeout,
                retries=retries,
                retry_backoff_s=retry_backoff_s,
                urlopen_fn=urlopen_fn,
            )
        )
        self._timeout = timeout
        self._retries = _clamp_retries(retries)
        self._retry_backoff_s = retry_backoff_s
        self._urlopen_fn = urlopen_fn

    def _request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
    ) -> tuple[int, bytes]:
        merged = dict(headers or {})
        merged["Authorization"] = f"Bearer {self._token_provider.get_token()}"
        try:
            return _execute_http_request(
                method=method,
                url=url,
                headers=merged,
                body=body,
                timeout=self._timeout,
                retries=self._retries,
                retry_backoff_s=self._retry_backoff_s,
                urlopen_fn=self._urlopen_fn,
            )
        except CloudApiError as exc:
            if exc.status_code == 401 and hasattr(self._token_provider, "invalidate"):
                self._token_provider.invalidate()  # type: ignore[attr-defined]
                merged["Authorization"] = f"Bearer {self._token_provider.get_token()}"
                return _execute_http_request(
                    method=method,
                    url=url,
                    headers=merged,
                    body=body,
                    timeout=self._timeout,
                    retries=0,
                    retry_backoff_s=0.0,
                    urlopen_fn=self._urlopen_fn,
                )
            raise


class CloudGcsClient(_AuthorizedGoogleClient):
    """Pure-stdlib Google Cloud Storage JSON API client."""

    def upload_bytes(
        self,
        bucket: str,
        object_name: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> dict[str, Any]:
        bkt = validate_cloud_bucket(bucket)
        obj = _validate_object_name(object_name)
        encoded_obj = urllib.parse.quote(obj, safe="")
        url = f"{GCS_API_BASE}/upload/storage/v1/b/{bkt}/o?uploadType=media&name={encoded_obj}"
        _, raw = self._request(
            "POST",
            url,
            headers={"Content-Type": content_type},
            body=data,
        )
        if not raw:
            return {}
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}

    def upload_file(
        self,
        bucket: str,
        object_name: str,
        local_path: Path,
        *,
        content_type: str = "application/octet-stream",
    ) -> dict[str, Any]:
        return self.upload_bytes(
            bucket,
            object_name,
            Path(local_path).read_bytes(),
            content_type=content_type,
        )

    def upload_json(self, bucket: str, object_name: str, payload: Any) -> dict[str, Any]:
        raw = json.dumps(payload, sort_keys=False).encode("utf-8")
        return self.upload_bytes(
            bucket,
            object_name,
            raw,
            content_type="application/json",
        )

    def download_bytes(self, bucket: str, object_name: str) -> bytes:
        bkt = validate_cloud_bucket(bucket)
        obj = _validate_object_name(object_name)
        encoded_obj = urllib.parse.quote(obj, safe="")
        url = f"{GCS_API_BASE}/storage/v1/b/{bkt}/o/{encoded_obj}?alt=media"
        _, raw = self._request("GET", url)
        return raw

    def download_file(self, bucket: str, object_name: str, dest_path: Path) -> Path:
        data = self.download_bytes(bucket, object_name)
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".gcs_dl_", dir=str(dest.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.replace(tmp_path, dest)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        return dest

    def download_json(self, bucket: str, object_name: str) -> Any:
        raw = self.download_bytes(bucket, object_name)
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CloudApiError(f"Invalid JSON in gs://{bucket}/{object_name}") from exc

    def object_exists(self, bucket: str, object_name: str) -> bool:
        bkt = validate_cloud_bucket(bucket)
        obj = _validate_object_name(object_name)
        encoded_obj = urllib.parse.quote(obj, safe="")
        url = f"{GCS_API_BASE}/storage/v1/b/{bkt}/o/{encoded_obj}"
        try:
            self._request("GET", url)
            return True
        except CloudApiError as exc:
            if exc.status_code == 404:
                return False
            raise

    def list_objects(self, bucket: str, prefix: str = "") -> list[dict[str, Any]]:
        bkt = validate_cloud_bucket(bucket)
        cleaned_prefix = prefix.lstrip("/")
        if ".." in cleaned_prefix.split("/"):
            raise SchemaValidationError("GCS prefix must not contain '..' path segments")

        items: list[dict[str, Any]] = []
        page_token: str | None = None
        while True:
            params: dict[str, str] = {}
            if cleaned_prefix:
                params["prefix"] = cleaned_prefix
            if page_token:
                params["pageToken"] = page_token
            qs = urllib.parse.urlencode(params)
            url = f"{GCS_API_BASE}/storage/v1/b/{bkt}/o" + (f"?{qs}" if qs else "")
            _, raw = self._request("GET", url)
            payload = json.loads(raw.decode("utf-8"))
            if isinstance(payload, dict):
                page_items = payload.get("items")
                if isinstance(page_items, list):
                    items.extend(it for it in page_items if isinstance(it, dict))
                next_tok = payload.get("nextPageToken")
                if isinstance(next_tok, str) and next_tok:
                    page_token = next_tok
                    continue
            break
        return items

    def delete_object(self, bucket: str, object_name: str) -> bool:
        bkt = validate_cloud_bucket(bucket)
        obj = _validate_object_name(object_name)
        encoded_obj = urllib.parse.quote(obj, safe="")
        url = f"{GCS_API_BASE}/storage/v1/b/{bkt}/o/{encoded_obj}"
        try:
            self._request("DELETE", url)
            return True
        except CloudApiError as exc:
            if exc.status_code == 404:
                return False
            raise


class CloudBuildClient(_AuthorizedGoogleClient):
    """Pure-stdlib Google Cloud Build API client (`builds.get`)."""

    def get_build(
        self,
        project_id: str,
        build_id: str,
        *,
        region: str | None = None,
    ) -> dict[str, Any]:
        proj = validate_cloud_project(project_id)
        if not isinstance(build_id, str) or not _BUILD_ID_RE.fullmatch(build_id):
            raise SchemaValidationError("build_id failed format validation")
        if region is not None and region != "global":
            if not isinstance(region, str) or not CLOUD_REGION_RE.fullmatch(region):
                raise SchemaValidationError("region failed format validation")
            url = f"{CLOUDBUILD_API_BASE}/v1/projects/{proj}/locations/{region}/builds/{build_id}"
        else:
            url = f"{CLOUDBUILD_API_BASE}/v1/projects/{proj}/builds/{build_id}"
        _, raw = self._request("GET", url)
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise CloudApiError("Cloud Build builds.get returned non-object payload")
        return parsed


class GitHubDispatchClient:
    """Pure-stdlib GitHub repository_dispatch API client."""

    def __init__(
        self,
        *,
        timeout: float = DEFAULT_HTTP_TIMEOUT_S,
        retries: int = MAX_HTTP_RETRIES,
        retry_backoff_s: float = 0.5,
        urlopen_fn: Callable[..., Any] | None = None,
    ) -> None:
        self._timeout = timeout
        self._retries = _clamp_retries(retries)
        self._retry_backoff_s = retry_backoff_s
        self._urlopen_fn = urlopen_fn

    def post_repository_dispatch(
        self,
        *,
        repo: str,
        token: str,
        event_type: str,
        client_payload: dict[str, Any] | None = None,
    ) -> None:
        validated_repo = validate_dispatch_repo(repo)
        if not isinstance(token, str) or not token.strip():
            raise SchemaValidationError("GitHub dispatch token must be non-empty")
        if not isinstance(event_type, str) or not event_type.strip():
            raise SchemaValidationError("GitHub dispatch event_type must be non-empty")

        url = f"{GITHUB_API_BASE}/repos/{validated_repo}/dispatches"
        body = json.dumps(
            {
                "event_type": event_type,
                "client_payload": client_payload or {},
            },
            sort_keys=False,
        ).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {token.strip()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "User-Agent": "swe-ai-bench",
        }
        _execute_http_request(
            method="POST",
            url=url,
            headers=headers,
            body=body,
            timeout=self._timeout,
            retries=self._retries,
            retry_backoff_s=self._retry_backoff_s,
            urlopen_fn=self._urlopen_fn,
        )
