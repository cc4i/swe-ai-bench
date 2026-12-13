#!/usr/bin/env python3
"""Generate release notes for a swe-ai-bench tag (stdlib Python 3.14 only).

Reads conventional commits in <previous tag>..<tag>, asks Gemini (Interactions API,
structured JSON output) for concise, component-tagged bullets, validates and scrubs
the output against secrets and workstation paths, and renders Markdown:

  ## Highlights / Breaking Changes / New Features / Bug Fixes / Improvements & Performance / Security
  <details> Install & verify </details>
  **Full Changelog**: https://github.com/<repo>/compare/<prev>...<tag>

Without GEMINI_API_KEY, or on any Gemini error, a deterministic grouped list is
rendered instead, so a release never fails on notes.
"""

from __future__ import annotations

import argparse
from collections import Counter
import dataclasses
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable
import urllib.error
import urllib.request

DEFAULT_MODEL = "gemini-4-hydrogen"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"
GEMINI_API_REVISION = "2026-05-20"
HTTP_TIMEOUT_S = 60
HTTP_RETRIES = 2
_sleep = time.sleep  # patched in tests

TAGS = (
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
)

SECTIONS = (
    ("highlights", "Highlights"),
    ("breaking_changes", "Breaking Changes"),
    ("features", "New Features"),
    ("fixes", "Bug Fixes"),
    ("improvements", "Improvements & Performance"),
    ("security", "Security"),
)
SECTION_KEYS = tuple(k for k, _ in SECTIONS)

_CONV = re.compile(r"^(?P<type>[a-z]+)(?:\((?P<scope>[^)]*)\))?(?P<bang>!)?:\s*(?P<desc>.+)$")
_BREAKING_FOOTER = re.compile(r"^BREAKING[ -]CHANGE:\s*\S", re.MULTILINE)
_SECURITY_WORDS = re.compile(
    r"\b(secrets?|redact\w*|credentials?|cve-\d+|vulnerab\w*|injection|ssrf|xss)\b", re.IGNORECASE
)
_TAG_RE = re.compile(r"^v[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9._-]+)?$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

# Reject or scrub workstation home-directory paths and common credential/token patterns
_SENSITIVE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"/(?:" + "Users" + r"|" + "home" + r")/[A-Za-z0-9._-]+(?:/[^\s`'\"]*)?"),
    re.compile(r"[A-Za-z]:\\" + "Users" + r"\\[A-Za-z0-9._-]+(?:\\[^\s`'\"]*)?"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\b(?:gh[pousr]|github_pat)_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bya29\.[A-Za-z0-9_.-]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._-]{16,}\b", re.IGNORECASE),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)

EXCLUDED_TYPES = {"docs", "chore", "ci", "test", "tests", "build", "style", "revert"}
EXCLUDED_SCOPES = {"sdlc", "ci", "lint", "test", "tests", "build", "deps", "release", "main"}
INTERNAL_PREFIXES = (".github/", ".sdlc/", "scripts/", "docs/", "evals/", ".agents/", ".claude/")

SCOPE_TAGS = {
    "miner": "Miner",
    "slicer": "Slicer",
    "slice": "Slicer",
    "refiner": "Slicer",
    "refine": "Slicer",
    "runner": "Runner",
    "adapters": "Runner",
    "sandbox": "Sandbox",
    "isolation": "Sandbox",
    "telemetry": "Telemetry",
    "pricing": "Telemetry",
    "models": "Telemetry",
    "report": "Report",
    "site": "Report",
    "cli": "CLI",
    "cloud": "Cloud",
    "gcs": "Cloud",
    "auth": "Cloud",
    "worker": "Cloud",
    "finalizer": "Cloud",
    "release": "Release",
    "docker": "Release",
    "prebake": "Release",
    "docs": "Docs",
    "ci": "CI",
    "sdlc": "CI",
}


@dataclasses.dataclass(frozen=True)
class Commit:
    sha: str
    subject: str
    body: str
    files: list[str]

    @property
    def short(self) -> str:
        return self.sha[:7]


@dataclasses.dataclass(frozen=True)
class Conventional:
    type: str
    scope: str
    breaking: bool
    description: str


@dataclasses.dataclass
class Item:
    tag: str
    text: str
    shas: list[str]


@dataclasses.dataclass
class Notes:
    sections: dict[str, list[Item]]


def contains_sensitive_data(text: str, extra_secrets: tuple[str, ...] = ()) -> bool:
    """Return True when text contains workstation paths, API tokens, or explicit secret strings."""
    for pat in _SENSITIVE_PATTERNS:
        if pat.search(text):
            return True
    for secret in extra_secrets:
        if secret and len(secret) >= 8 and secret in text:
            return True
    return False


def scrub_sensitive_data(text: str, extra_secrets: tuple[str, ...] = ()) -> str:
    """Replace workstation paths and secret tokens in text with [REDACTED]."""
    out = text
    for secret in extra_secrets:
        if secret and len(secret) >= 8:
            out = out.replace(secret, "[REDACTED]")
    for pat in _SENSITIVE_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out


def parse_conventional(subject: str, body: str) -> Conventional | None:
    m = _CONV.match(subject.strip())
    if not m:
        return None
    return Conventional(
        type=m.group("type").lower(),
        scope=(m.group("scope") or "").strip().lower(),
        breaking=bool(m.group("bang")) or bool(_BREAKING_FOOTER.search(body or "")),
        description=m.group("desc").strip(),
    )


def _is_internal(commit: Commit, conv: Conventional) -> bool:
    scopes = {s.strip() for s in conv.scope.split(",") if s.strip()}
    if conv.type in EXCLUDED_TYPES or (scopes and scopes <= EXCLUDED_SCOPES):
        return True
    return bool(commit.files) and all(f.startswith(INTERNAL_PREFIXES) for f in commit.files)


def classify(commit: Commit) -> str | None:
    """Return the section key for a user-facing commit, or None when it is excluded."""
    conv = parse_conventional(commit.subject, commit.body)
    if conv is None or _is_internal(commit, conv):
        return None
    if conv.type == "security" or conv.scope in {"sec", "security"}:
        return "security"
    if conv.type == "feat":
        return "features"
    if conv.type == "fix":
        if _SECURITY_WORDS.search(f"{conv.description}\n{commit.body}"):
            return "security"
        return "fixes"
    if conv.type in {"perf", "refactor"}:
        return "improvements"
    return None


def is_breaking(commit: Commit) -> bool:
    conv = parse_conventional(commit.subject, commit.body)
    return bool(conv and conv.breaking and not _is_internal(commit, conv))


def _path_tag(path: str) -> str | None:
    name = path.rsplit("/", 1)[-1]
    if "miner" in name:
        return "Miner"
    if "slicer" in name or "refiner" in name:
        return "Slicer"
    if "runner" in name or "adapters" in name:
        return "Runner"
    if "sandbox" in name:
        return "Sandbox"
    if "telemetry" in name or "models" in name:
        return "Telemetry"
    if "report" in name or "site" in name:
        return "Report"
    if "cli.py" == name:
        return "CLI"
    if "cloud" in name:
        return "Cloud"
    if path.startswith("docker/") or "release" in name or "prebake" in name:
        return "Release"
    if path.startswith("docs/") or path.endswith(".md"):
        return "Docs"
    if path.startswith((".github/", ".sdlc/", "scripts/")):
        return "CI"
    return None


def component_tag(commit: Commit) -> str:
    conv = parse_conventional(commit.subject, commit.body)
    if conv:
        first_scope = conv.scope.split(",")[0].strip()
        if first_scope in SCOPE_TAGS:
            return SCOPE_TAGS[first_scope]
    votes = Counter(
        t for t in (_path_tag(f) for f in commit.files if not f.startswith("tests/")) if t
    )
    if votes:
        return votes.most_common(1)[0][0]
    return "Runner"


def _sentence(text: str) -> str:
    text = " ".join(text.split()).rstrip(".")
    return text[:1].upper() + text[1:] if text else text


def fallback_notes(commits: list[Commit]) -> Notes:
    sections: dict[str, list[Item]] = {k: [] for k in SECTION_KEYS}
    for cm in commits:
        conv = parse_conventional(cm.subject, cm.body)
        section = classify(cm)
        if conv is None or section is None and not is_breaking(cm):
            continue
        clean_desc = scrub_sensitive_data(conv.description)
        item = Item(tag=component_tag(cm), text=_sentence(clean_desc), shas=[cm.short])
        if section:
            sections[section].append(item)
        if is_breaking(cm):
            sections["breaking_changes"].append(dataclasses.replace(item))
    ranked = sections["breaking_changes"] + [
        i for i in sections["features"] if i not in sections["breaking_changes"]
    ]
    sections["highlights"] = [dataclasses.replace(i) for i in ranked[:3]]
    return Notes(sections=sections)


_SYSTEM = """You write release notes for swe-ai-bench, an automated Snapshot-Patch-Verify SWE AI benchmark harness.
Write for benchmark engineers and operators, in a crisp technical release style.
Rules:
- Each bullet is one plain sentence of at most 25 words describing the user-visible outcome.
- No marketing adjectives, no emojis, no internal jargon, no workstation paths, and no secrets or tokens.
- Merge closely related commits into one bullet; never invent changes not present in the input.
- Every bullet cites only commit SHAs from the input and uses one tag from the allowed list.
- highlights: the 3 to 5 most important user-facing changes. Other sections may repeat a highlight in more detail.
- Leave a section empty when nothing fits. Omit purely internal changes (CI, lint, tests, docs bookkeeping).
"""


def _item_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "tag": {"type": "string", "enum": list(TAGS)},
            "text": {"type": "string"},
            "commits": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["tag", "text", "commits"],
    }


def response_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {k: {"type": "array", "items": _item_schema()} for k in SECTION_KEYS},
        "required": list(SECTION_KEYS),
    }


def _prompt(commits: list[Commit]) -> str:
    lines = ["Allowed tags: " + ", ".join(TAGS), "", "Commits:"]
    for cm in commits:
        section = classify(cm)
        breaking = is_breaking(cm)
        if section is None and not breaking:
            continue
        body = scrub_sensitive_data(" ".join(cm.body.split())[:600])
        subj = scrub_sensitive_data(cm.subject)
        lines.append(
            f"- sha={cm.short} | suggested_section={section or 'breaking_changes'}"
            f" | suggested_tag={component_tag(cm)} | breaking={'yes' if breaking else 'no'} | {subj}"
        )
        if body:
            lines.append(f"  details: {body}")
    return "\n".join(lines)


def _http_post(url: str, body: bytes, headers: dict[str, str]) -> bytes:
    if not url.startswith("https://generativelanguage.googleapis.com/"):
        raise ValueError(f"Refusing non-allowlisted Gemini endpoint: {url}")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:  # noqa: S310 (allowlisted https endpoint)
        return bytes(resp.read())


def _extract_text(payload: dict[str, Any]) -> str:
    if isinstance(payload.get("output_text"), str):
        return str(payload["output_text"])
    for step in reversed(payload.get("steps") or []):
        if isinstance(step, dict) and step.get("type") == "model_output":
            parts = [
                str(c.get("text", ""))
                for c in (step.get("content") or [])
                if isinstance(c, dict) and c.get("type") == "text"
            ]
            if parts:
                return "".join(parts)
    return ""


def _validate(doc: object, known: set[str], extra_secrets: tuple[str, ...] = ()) -> Notes | None:
    if not isinstance(doc, dict) or any(not isinstance(doc.get(k), list) for k in SECTION_KEYS):
        return None
    sections: dict[str, list[Item]] = {}
    for key in SECTION_KEYS:
        items: list[Item] = []
        for raw in doc[key]:
            if not isinstance(raw, dict) or raw.get("tag") not in TAGS:
                continue
            text = " ".join(str(raw.get("text", "")).split()).lstrip("- ").strip()
            if contains_sensitive_data(text, extra_secrets=extra_secrets):
                # Reject tainted Gemini items strictly so secret/path leaks trigger fallback or omission
                return None
            shas = [s for s in (raw.get("commits") or []) if isinstance(s, str) and s[:7] in known]
            shas = list(dict.fromkeys(s[:7] for s in shas))
            if text and len(text) <= 300 and shas:
                items.append(Item(tag=str(raw["tag"]), text=text, shas=shas))
        sections[key] = items
    if not any(sections.values()):
        return None
    return Notes(sections=sections)


def gemini_notes(
    commits: list[Commit],
    model: str,
    api_key: str,
    post: Callable[[str, bytes, dict[str, str]], bytes] | None = None,
) -> Notes | None:
    """Ask Gemini for structured notes; return None on any failure (caller falls back)."""
    if not api_key:
        return None
    post_fn = post or _http_post
    known = {cm.short for cm in commits}
    body = json.dumps(
        {
            "model": model,
            "system_instruction": _SYSTEM,
            "input": _prompt(commits),
            "response_format": {
                "type": "text",
                "mime_type": "application/json",
                "schema": response_schema(),
            },
            "generation_config": {"temperature": 0.2},
            "store": False,
        }
    ).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
        "Api-Revision": GEMINI_API_REVISION,
    }
    for attempt in range(HTTP_RETRIES + 1):
        try:
            raw = post_fn(GEMINI_URL, body, headers)
            payload = json.loads(raw)
            doc = json.loads(_extract_text(payload))
            return _validate(doc, known, extra_secrets=(api_key,))
        except urllib.error.HTTPError as exc:
            print(f"release-notes: Gemini HTTP {exc.code} (attempt {attempt + 1})", file=sys.stderr)
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            print(
                f"release-notes: Gemini error {type(exc).__name__} (attempt {attempt + 1})",
                file=sys.stderr,
            )
            if isinstance(exc, (ValueError, TypeError, AttributeError)):
                return None
        if attempt < HTTP_RETRIES:
            _sleep(2 * (attempt + 1))
    return None


def build_notes(
    commits: list[Commit],
    model: str,
    api_key: str,
    post: Callable[[str, bytes, dict[str, str]], bytes] | None = None,
) -> tuple[Notes, str]:
    notes = gemini_notes(commits, model=model, api_key=api_key, post=post)
    if notes is not None:
        return notes, model
    return fallback_notes(commits), "fallback"


def _footer(repo: str, tag: str, version: str) -> str:
    wheel_name = f"swe_ai_bench-{version}-py3-none-any.whl"
    zip_name = f"swe-ai-bench-{tag}.zip"
    return f"""<details>
<summary>Install &amp; verify</summary>

```bash
# Download GitHub Release archive and verify SHA-256 checksum
curl -fsSLO "https://github.com/{repo}/releases/download/{tag}/{zip_name}"
curl -fsSLO "https://github.com/{repo}/releases/download/{tag}/checksums.txt"
sha256sum -c checksums.txt --ignore-missing

# Verify SLSA build provenance and install wheel
gh attestation verify "{zip_name}" --repo "{repo}"
uv pip install "https://github.com/{repo}/releases/download/{tag}/{wheel_name}"
swe-ai-bench --version
```

Every release ships GitHub Release `.zip`, wheel, and sdist archives, SHA-256 checksums, SPDX SBOMs, and SLSA provenance attestations.

</details>"""


def render(
    notes: Notes,
    repo: str,
    prev: str,
    tag: str,
    version: str,
    model_label: str,
    full_shas: dict[str, str] | None = None,
) -> str:
    full_shas = full_shas or {}
    out: list[str] = [f"<!-- swe-ai-bench-release-notes: model={model_label} -->", ""]
    for key, heading in SECTIONS:
        items = notes.sections.get(key) or []
        if not items:
            continue
        out.append(f"## {heading}")
        out.append("")
        for it in items:
            refs = ", ".join(
                f"[{s}](https://github.com/{repo}/commit/{full_shas.get(s, s)})" for s in it.shas
            )
            clean_text = scrub_sensitive_data(it.text).rstrip(".")
            out.append(f"- **[{it.tag}]** {clean_text} ({refs})")
        out.append("")
    out.append(_footer(repo, tag, version))
    out.append("")
    compare = (
        f"https://github.com/{repo}/compare/{prev}...{tag}"
        if prev
        else f"https://github.com/{repo}/commits/{tag}"
    )
    out.append(f"**Full Changelog**: {compare}")
    rendered = "\n".join(out) + "\n"
    if contains_sensitive_data(rendered):
        raise ValueError("Rendered release notes failed secret/path scrub check.")
    return rendered


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def previous_tag(tag: str) -> str:
    res = subprocess.run(
        ["git", "describe", "--tags", "--abbrev=0", f"{tag}^"],
        capture_output=True,
        text=True,
    )
    return res.stdout.strip() if res.returncode == 0 else ""


def collect_commits(prev: str, tag: str) -> list[Commit]:
    rng = f"{prev}..{tag}" if prev else tag
    raw = _git("log", "--no-merges", "--format=%H%x1f%s%x1f%b%x1e", rng)
    commits: list[Commit] = []
    for rec in raw.split("\x1e"):
        rec = rec.strip("\n")
        if not rec:
            continue
        sha, subject, body = (rec.split("\x1f") + ["", ""])[:3]
        files = [f for f in _git("show", "--name-only", "--format=", sha).splitlines() if f]
        commits.append(
            Commit(sha=sha.strip(), subject=subject.strip(), body=body.strip(), files=files)
        )
    commits.reverse()
    return commits


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--tag", required=True)
    ap.add_argument("--prev", default=None, help="previous tag (default: git describe <tag>^)")
    ap.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", "cc4i/swe-ai-bench"))
    ap.add_argument(
        "--model",
        default=os.environ.get("SWE_AI_BENCH_RELEASE_NOTES_MODEL") or DEFAULT_MODEL,
    )
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--publish", action="store_true")
    args = ap.parse_args(argv)

    if not _TAG_RE.match(args.tag):
        print(f"release-notes: invalid tag format: {args.tag!r}", file=sys.stderr)
        return 2
    if not _REPO_RE.match(args.repo):
        print(f"release-notes: invalid repo slug: {args.repo!r}", file=sys.stderr)
        return 2

    prev = args.prev if args.prev is not None else previous_tag(args.tag)
    commits = collect_commits(prev, args.tag)
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    notes, label = build_notes(commits, model=args.model, api_key=api_key)
    md = render(
        notes,
        repo=args.repo,
        prev=prev,
        tag=args.tag,
        version=args.tag.lstrip("v"),
        model_label=label,
        full_shas={cm.short: cm.sha for cm in commits},
    )
    if contains_sensitive_data(md, extra_secrets=(api_key,)):
        print("release-notes: output failed secret/path verification", file=sys.stderr)
        return 2

    print(
        f"release-notes: {args.tag} ({len(commits)} commits since {prev or 'root'}) via {label}",
        file=sys.stderr,
    )

    if args.dry_run:
        sys.stdout.write(md)
        return 0
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".md", delete=False) as tf:
        tf.write(md)
        path = tf.name
    try:
        subprocess.run(
            ["gh", "release", "edit", args.tag, "--repo", args.repo, "--notes-file", path],
            check=True,
        )
    finally:
        os.unlink(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
