"""Pure-stdlib static GitHub Pages leaderboard generator for swe-ai-bench."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import html
import json
import os
from pathlib import Path
from typing import Any

from swe_ai_bench import __version__
from swe_ai_bench.cloud_schemas import (
    LeaderboardEntry,
    LeaderboardSnapshot,
    SchemaValidationError,
    scrub_harness_image,
)


DEFAULT_SITE_TITLE = "swe-ai-bench — Cross-Harness Benchmark Leaderboard"
SITE_CSP = (
    "default-src 'none'; "
    "style-src 'self'; "
    "script-src 'self'; "
    "img-src 'self' data:; "
    "connect-src 'self';"
)


class SiteBuildError(ValueError):
    """Raised when leaderboard snapshots fail validation or cannot build cleanly."""


@dataclass(frozen=True)
class SiteBuildResult:
    output_dir: Path
    snapshot_count: int
    latest_sweep_id: str


def _safe_json_for_js(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _ensure_safe_dir(path_obj: Path, ctx: str) -> Path:
    if not path_obj.exists():
        raise SiteBuildError(f"{ctx} does not exist: {path_obj}")
    if os.path.islink(path_obj):
        raise SiteBuildError(f"Refusing symlink {ctx}: {path_obj}")
    if not path_obj.is_dir():
        raise SiteBuildError(f"{ctx} is not a directory: {path_obj}")
    return path_obj.resolve()


def _sanitize_snapshot(snapshot: LeaderboardSnapshot) -> LeaderboardSnapshot:
    scrubbed_entries = [
        LeaderboardEntry(
            language=entry.language,
            harness=entry.harness,
            harness_transport=entry.harness_transport,
            model=entry.model,
            config_id=entry.config_id,
            harness_version=entry.harness_version,
            harness_image=scrub_harness_image(entry.harness_image, harness=entry.harness),
            tasks_passed=entry.tasks_passed,
            tasks_total=entry.tasks_total,
            pass_at_1=entry.pass_at_1,
            avg_cost_usd=entry.avg_cost_usd,
            cprt_usd=entry.cprt_usd,
            avg_turns=entry.avg_turns,
            median_latency_s=entry.median_latency_s,
            failure_counts=dict(entry.failure_counts),
        )
        for entry in snapshot.entries
    ]
    sanitized = LeaderboardSnapshot(
        schema_version=snapshot.schema_version,
        sweep_id=snapshot.sweep_id,
        created_at=snapshot.created_at,
        trigger_reason=snapshot.trigger_reason,
        swe_ai_bench_version=snapshot.swe_ai_bench_version,
        harness_versions=dict(snapshot.harness_versions),
        suites=list(snapshot.suites),
        entries=scrubbed_entries,
    )
    return LeaderboardSnapshot.from_dict(sanitized.to_dict())


def _load_snapshots(snapshots_dir: Path) -> list[LeaderboardSnapshot]:
    resolved_dir = _ensure_safe_dir(snapshots_dir, "snapshots directory")
    loaded: list[LeaderboardSnapshot] = []
    seen_ids: set[str] = set()

    for child in sorted(resolved_dir.iterdir(), key=lambda p: p.name):
        if child.name.startswith("."):
            continue
        if os.path.islink(child):
            raise SiteBuildError(f"Refusing symlink inside snapshots directory: {child}")
        if not child.is_file() or child.suffix != ".json":
            continue
        resolved_child = child.resolve()
        try:
            resolved_child.relative_to(resolved_dir)
        except ValueError as exc:
            raise SiteBuildError(f"Snapshot path escapes snapshots directory: {child}") from exc
        try:
            raw_obj = json.loads(resolved_child.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SiteBuildError(f"Malformed snapshot JSON in {child.name}: {exc}") from exc
        try:
            snap = LeaderboardSnapshot.from_dict(raw_obj)
        except SchemaValidationError as exc:
            raise SiteBuildError(f"Invalid LeaderboardSnapshot in {child.name}: {exc}") from exc
        if snap.sweep_id in seen_ids:
            raise SiteBuildError(f"Duplicate sweep_id '{snap.sweep_id}' across snapshot files")
        seen_ids.add(snap.sweep_id)
        loaded.append(_sanitize_snapshot(snap))

    if not loaded:
        raise SiteBuildError(f"No valid *.json LeaderboardSnapshot files found in {snapshots_dir}")

    return loaded


def _render_index_html(title: str) -> str:
    safe_title = html.escape(title.strip() or DEFAULT_SITE_TITLE, quote=True)
    safe_ver = html.escape(f"v{__version__}", quote=True)
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="color-scheme" content="light dark">
  <meta name="description" content="swe-ai-bench: Reproducible cross-harness software engineering benchmarks across Python and Go.">
  <meta http-equiv="Content-Security-Policy" content="{SITE_CSP}">
  <title>{safe_title}</title>
  <link rel="stylesheet" href="assets/site.css">
</head>
<body>
  <header class="topbar">
    <div class="container topbar-inner">
      <a class="brand" href="#top">
        <span>swe-ai-bench</span>
        <span class="version-chip mono" id="package-version-chip">{safe_ver}</span>
      </a>
      <nav class="nav" aria-label="Primary">
        <a href="#leaderboard">Leaderboard</a>
        <a href="#trends">Trends</a>
        <a href="#quickstart">Quickstart</a>
        <button id="theme-toggle" class="btn-ghost" type="button" aria-label="Toggle light or dark theme">Theme: Auto</button>
      </nav>
    </div>
  </header>

  <main id="top" class="container">
    <section class="hero">
      <div class="hero-head">
        <div>
          <h1 id="site-heading">{safe_title}</h1>
          <p class="subtitle">
            Pinned public Python &amp; Go suites comparing <span class="mono">agy</span> and
            <span class="mono">claude-code</span> (via loopback LiteLLM) on uniform Cloud Build VMs.
          </p>
        </div>
        <div class="meta-stamp mono" id="snapshot-stamp">Loading snapshot…</div>
      </div>

      <div class="kpis" id="kpi-strip"></div>
    </section>

    <section id="leaderboard" class="panel" aria-labelledby="lb-heading">
      <div class="panel-head">
        <div>
          <h2 id="lb-heading" class="panel-title">Leaderboard</h2>
          <p class="panel-desc">Model and harness comparison ranked by resolved rate and cost efficiency.</p>
        </div>
        <div class="controls">
          <div class="segmented" role="group" aria-label="Language filter" id="lang-filter-group">
            <button type="button" data-lang="all" aria-pressed="true">All</button>
            <button type="button" data-lang="python" aria-pressed="false">Python</button>
            <button type="button" data-lang="go" aria-pressed="false">Go</button>
          </div>
          <div class="segmented" role="group" aria-label="Harness filter" id="harness-filter-group">
            <button type="button" data-harness="all" aria-pressed="true">All Harnesses</button>
            <button type="button" data-harness="agy" aria-pressed="false">agy</button>
            <button type="button" data-harness="claude" aria-pressed="false">claude · LiteLLM</button>
          </div>
          <div class="segmented" role="group" aria-label="View mode">
            <button type="button" data-view="table" aria-pressed="true">Table</button>
            <button type="button" data-view="scatter" aria-pressed="false">Frontier Plot</button>
          </div>
        </div>
      </div>

      <div id="table-view" class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Configuration</th>
              <th><button class="sort-btn" type="button" data-sort="pass_at_1">Pass@1</button></th>
              <th><button class="sort-btn" type="button" data-sort="cprt_usd">CPRT</button></th>
              <th><button class="sort-btn" type="button" data-sort="avg_cost_usd">Avg Cost</button></th>
              <th><button class="sort-btn" type="button" data-sort="avg_turns">Turns</button></th>
              <th><button class="sort-btn" type="button" data-sort="median_latency_s">Median Time</button></th>
            </tr>
          </thead>
          <tbody id="lb-body"></tbody>
        </table>
      </div>

      <div id="scatter-view" class="chart-wrap hidden">
        <div class="chart-legend" id="scatter-legend"></div>
        <svg id="scatter-svg" class="chart" viewBox="0 0 760 360" role="img" aria-label="Pass at 1 versus average cost scatter chart"></svg>
      </div>

      <div class="hint-bar">
        <span>Click any configuration row or point for per-language breakdown, failure counts, CLI version, and image digest.</span>
        <span class="mono" id="snapshot-versions-summary">Machine: E2_HIGHCPU_8</span>
      </div>
    </section>

    <section id="trends" class="panel" aria-labelledby="trends-heading">
      <div class="panel-head">
        <div>
          <h2 id="trends-heading" class="panel-title">CLI &amp; Model Version Trends</h2>
          <p class="panel-desc">Automated snapshots triggered on harness CLI upgrades, model config updates, and releases.</p>
        </div>
        <div class="controls">
          <div class="segmented" role="group" aria-label="Trend metric">
            <button type="button" data-trend="pass" aria-pressed="true">Pass@1 (%)</button>
            <button type="button" data-trend="cprt" aria-pressed="false">CPRT ($)</button>
          </div>
        </div>
      </div>
      <div class="chart-wrap">
        <div class="chart-legend" id="trend-legend"></div>
        <svg id="trend-svg" class="chart" viewBox="0 0 760 280" role="img" aria-label="Leaderboard trend across releases"></svg>
      </div>
    </section>

    <section id="quickstart" class="panel" aria-labelledby="qs-heading">
      <div class="panel-head">
        <div>
          <h2 id="qs-heading" class="panel-title">Quickstart</h2>
          <p class="panel-desc">Run locally or dispatch uniform polyglot Cloud Build shards.</p>
        </div>
        <div class="segmented" role="tablist" aria-label="Quickstart modes">
          <button type="button" role="tab" data-qs="install" aria-selected="true">Install</button>
          <button type="button" role="tab" data-qs="local" aria-selected="false">Local Sweep</button>
          <button type="button" role="tab" data-qs="cloud" aria-selected="false">Cloud Build</button>
        </div>
      </div>
      <div class="code-box">
        <div class="code-header">
          <span class="panel-desc" id="qs-caption"></span>
          <button id="copy-cmd" class="btn-ghost" type="button">Copy command</button>
        </div>
        <pre class="cmd"><code id="qs-code"></code></pre>
      </div>
    </section>
  </main>

  <footer class="container">
    <span>Built from validated <span class="mono">LeaderboardSnapshot</span> JSON artifacts.</span>
    <span class="mono">swe-ai-bench · Zero runtime dependencies</span>
  </footer>

  <dialog id="detail-dialog" closedby="any" aria-labelledby="dlg-title">
    <div class="dlg-head">
      <div>
        <strong id="dlg-title"></strong>
        <div class="panel-desc mono" id="dlg-subtitle"></div>
      </div>
      <button id="dlg-close" class="btn-ghost" type="button">Close</button>
    </div>
    <div class="dlg-body" id="dlg-body"></div>
  </dialog>

  <script defer src="data/bootstrap.js"></script>
  <script defer src="assets/site.js"></script>
</body>
</html>
"""


_SITE_CSS = """\
:root {
  color-scheme: light dark;

  --bg-light: #fafafa;
  --bg-dark: #111315;
  --surface-light: #ffffff;
  --surface-dark: #181b1f;
  --surface-muted-light: #f3f4f6;
  --surface-muted-dark: #20242a;
  --text-light: #111827;
  --text-dark: #f3f4f6;
  --muted-light: #525a65;
  --muted-dark: #9ca3af;
  --border-light: #e5e7eb;
  --border-dark: #2a2f37;

  --agy-light: #2563eb;
  --agy-dark: #60a5fa;
  --agy-soft-light: #eff6ff;
  --agy-soft-dark: #172554;

  --claude-light: #d97706;
  --claude-dark: #fbbf24;
  --claude-soft-light: #fffbeb;
  --claude-soft-dark: #451a03;

  --codex-light: #0f766e;
  --codex-dark: #2dd4bf;
  --codex-soft-light: #f0fdfa;
  --codex-soft-dark: #134e4a;

  --pass-light: #15803d;
  --pass-dark: #4ade80;

  --series-0-light: #2563eb;
  --series-0-dark: #60a5fa;
  --series-1-light: #059669;
  --series-1-dark: #34d399;
  --series-2-light: #7c3aed;
  --series-2-dark: #a78bfa;
  --series-3-light: #d97706;
  --series-3-dark: #fbbf24;
  --series-4-light: #e11d48;
  --series-4-dark: #fb7185;
  --series-5-light: #0891b2;
  --series-5-dark: #22d3ee;

  --bg: var(--bg-light);
  --surface: var(--surface-light);
  --surface-muted: var(--surface-muted-light);
  --text: var(--text-light);
  --muted: var(--muted-light);
  --border: var(--border-light);
  --agy: var(--agy-light);
  --agy-soft: var(--agy-soft-light);
  --claude: var(--claude-light);
  --claude-soft: var(--claude-soft-light);
  --codex: var(--codex-light);
  --codex-soft: var(--codex-soft-light);
  --pass: var(--pass-light);
  --series-0: var(--series-0-light);
  --series-1: var(--series-1-light);
  --series-2: var(--series-2-light);
  --series-3: var(--series-3-light);
  --series-4: var(--series-4-light);
  --series-5: var(--series-5-light);
  --accent: var(--agy);
}

@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    --bg: var(--bg-dark);
    --surface: var(--surface-dark);
    --surface-muted: var(--surface-muted-dark);
    --text: var(--text-dark);
    --muted: var(--muted-dark);
    --border: var(--border-dark);
    --agy: var(--agy-dark);
    --agy-soft: var(--agy-soft-dark);
    --claude: var(--claude-dark);
    --claude-soft: var(--claude-soft-dark);
    --codex: var(--codex-dark);
    --codex-soft: var(--codex-soft-dark);
    --pass: var(--pass-dark);
    --series-0: var(--series-0-dark);
    --series-1: var(--series-1-dark);
    --series-2: var(--series-2-dark);
    --series-3: var(--series-3-dark);
    --series-4: var(--series-4-dark);
    --series-5: var(--series-5-dark);
    --accent: var(--agy);
  }
}

@supports (color: light-dark(white, black)) {
  :root {
    --bg: light-dark(var(--bg-light), var(--bg-dark));
    --surface: light-dark(var(--surface-light), var(--surface-dark));
    --surface-muted: light-dark(var(--surface-muted-light), var(--surface-muted-dark));
    --text: light-dark(var(--text-light), var(--text-dark));
    --muted: light-dark(var(--muted-light), var(--muted-dark));
    --border: light-dark(var(--border-light), var(--border-dark));
    --agy: light-dark(var(--agy-light), var(--agy-dark));
    --agy-soft: light-dark(var(--agy-soft-light), var(--agy-soft-dark));
    --claude: light-dark(var(--claude-light), var(--claude-dark));
    --claude-soft: light-dark(var(--claude-soft-light), var(--claude-soft-dark));
    --codex: light-dark(var(--codex-light), var(--codex-dark));
    --codex-soft: light-dark(var(--codex-soft-light), var(--codex-soft-dark));
    --pass: light-dark(var(--pass-light), var(--pass-dark));
    --series-0: light-dark(var(--series-0-light), var(--series-0-dark));
    --series-1: light-dark(var(--series-1-light), var(--series-1-dark));
    --series-2: light-dark(var(--series-2-light), var(--series-2-dark));
    --series-3: light-dark(var(--series-3-light), var(--series-3-dark));
    --series-4: light-dark(var(--series-4-light), var(--series-4-dark));
    --series-5: light-dark(var(--series-5-light), var(--series-5-dark));
    --accent: var(--agy);
  }
}

html[data-theme="light"] { color-scheme: light; }
html[data-theme="dark"] { color-scheme: dark; }

* { box-sizing: border-box; }

html {
  scroll-behavior: smooth;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
  background: var(--bg);
  color: var(--text);
  accent-color: var(--accent);
  -webkit-font-smoothing: antialiased;
}

@media (prefers-reduced-motion: reduce) {
  html { scroll-behavior: auto; }
  * { transition-duration: 0.001ms !important; animation-duration: 0.001ms !important; }
}

body {
  margin: 0;
  line-height: 1.5;
  font-size: 15px;
}

code, pre, .mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
}

.tabular { font-variant-numeric: tabular-nums; }

.container {
  max-width: 1080px;
  margin: 0 auto;
  padding: 0 24px;
}

.topbar {
  position: sticky;
  top: 0;
  z-index: 20;
  background: var(--bg);
  border-bottom: 1px solid var(--border);
}

.topbar-inner {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  min-height: 58px;
  flex-wrap: wrap;
}

.brand {
  display: flex;
  align-items: center;
  gap: 10px;
  font-weight: 600;
  font-size: 15px;
  letter-spacing: -0.01em;
  text-decoration: none;
  color: var(--text);
}

.version-chip {
  font-size: 12px;
  font-weight: 500;
  padding: 2px 8px;
  border-radius: 999px;
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--muted);
}

.nav {
  display: flex;
  align-items: center;
  gap: 18px;
  flex-wrap: wrap;
}

.nav a {
  color: var(--muted);
  text-decoration: none;
  font-size: 14px;
  font-weight: 500;
}

.nav a:hover, .nav a:focus-visible { color: var(--text); }

.btn-ghost {
  background: var(--surface);
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 6px 11px;
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
}

.btn-ghost:hover { background: var(--surface-muted); }

main {
  padding: 36px 0 64px;
  display: grid;
  gap: 32px;
}

.hero { display: grid; gap: 18px; }

.hero-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-end;
  gap: 16px;
  flex-wrap: wrap;
}

h1 {
  margin: 0;
  font-size: clamp(26px, 3.2vw, 34px);
  font-weight: 650;
  letter-spacing: -0.025em;
  line-height: 1.15;
}

.subtitle {
  margin: 6px 0 0;
  color: var(--muted);
  font-size: 15px;
  max-width: 68ch;
}

.meta-stamp {
  font-size: 12px;
  color: var(--muted);
  padding: 6px 10px;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--surface);
  white-space: nowrap;
}

.kpis {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
}

@media (max-width: 720px) {
  .kpis { grid-template-columns: 1fr; }
}

.kpi {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 16px 18px;
}

.kpi-label {
  font-size: 12px;
  font-weight: 500;
  color: var(--muted);
  text-transform: uppercase;
  letter-spacing: 0.04em;
}

.kpi-value {
  margin-top: 6px;
  font-size: 24px;
  font-weight: 650;
  letter-spacing: -0.02em;
}

.kpi-sub {
  margin-top: 2px;
  font-size: 13px;
  color: var(--muted);
}

.panel {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 12px;
  overflow: hidden;
}

.panel-head {
  padding: 18px 20px;
  border-bottom: 1px solid var(--border);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  flex-wrap: wrap;
}

.panel-title {
  margin: 0;
  font-size: 17px;
  font-weight: 600;
  letter-spacing: -0.01em;
}

.panel-desc {
  margin: 2px 0 0;
  font-size: 13px;
  color: var(--muted);
}

.controls {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.segmented {
  display: inline-flex;
  background: var(--surface-muted);
  padding: 3px;
  border-radius: 8px;
  border: 1px solid var(--border);
  gap: 2px;
}

.segmented button {
  background: transparent;
  border: 0;
  color: var(--muted);
  font-size: 13px;
  font-weight: 500;
  padding: 5px 10px;
  border-radius: 6px;
  cursor: pointer;
}

.segmented button[aria-pressed="true"],
.segmented button[aria-selected="true"] {
  background: var(--surface);
  color: var(--text);
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.08);
}

.table-wrap { overflow-x: auto; }

table {
  width: 100%;
  border-collapse: collapse;
  text-align: left;
  font-size: 14px;
}

th {
  font-size: 12px;
  font-weight: 600;
  color: var(--muted);
  padding: 11px 16px;
  border-bottom: 1px solid var(--border);
  white-space: nowrap;
  background: var(--surface);
}

th button.sort-btn {
  all: unset;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: inherit;
}

th button.sort-btn:hover, th button.sort-btn:focus-visible { color: var(--text); }

td {
  padding: 13px 16px;
  border-bottom: 1px solid var(--border);
  vertical-align: middle;
  white-space: nowrap;
}

tbody tr {
  cursor: pointer;
  transition: background-color 120ms ease;
}

tbody tr:hover { background: var(--surface-muted); }
tbody tr:last-child td { border-bottom: 0; }

.config-cell {
  display: flex;
  align-items: center;
  gap: 10px;
}

.model-name { font-weight: 600; }

.harness-pill {
  font-size: 11.5px;
  font-weight: 500;
  padding: 2px 8px;
  border-radius: 999px;
}

.harness-pill.agy { color: var(--agy); background: var(--agy-soft); }
.harness-pill.claude { color: var(--claude); background: var(--claude-soft); }
.harness-pill.codex { color: var(--codex); background: var(--codex-soft); }
.harness-pill.custom { color: var(--muted); background: var(--surface-muted); }

.pass-wrap {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 130px;
}

.bar-track {
  flex: 1;
  height: 6px;
  background: var(--surface-muted);
  border-radius: 999px;
  overflow: hidden;
  min-width: 60px;
}

.bar-fill {
  height: 100%;
  border-radius: 999px;
  background: var(--agy);
}

.bar-fill.claude { background: var(--claude); }
.bar-fill.codex { background: var(--codex); }

.hint-bar {
  padding: 10px 20px;
  border-top: 1px solid var(--border);
  font-size: 12.5px;
  color: var(--muted);
  display: flex;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.chart-wrap { padding: 20px; }

.chart-legend {
  display: flex;
  gap: 8px 14px;
  align-items: center;
  font-size: 12.5px;
  color: var(--muted);
  margin-bottom: 12px;
  flex-wrap: wrap;
}

.legend-item {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 3px 8px;
  border-radius: 6px;
  border: 1px solid transparent;
  cursor: pointer;
  color: var(--text);
  transition: background-color 120ms ease, border-color 120ms ease;
}

.legend-item:hover, .legend-item:focus-visible {
  background: var(--surface-muted);
  border-color: var(--border);
}

.legend-note {
  margin-left: auto;
  font-size: 12px;
  color: var(--muted);
}

svg.chart {
  width: 100%;
  height: auto;
  display: block;
  overflow: visible;
}

.axis-line { stroke: var(--border); stroke-width: 1; }
.grid-line { stroke: var(--border); stroke-width: 1; stroke-dasharray: 2 3; opacity: 0.7; }
.leader-line { stroke: var(--muted); stroke-width: 1; stroke-dasharray: 2 2; opacity: 0.7; fill: none; }
.axis-text { fill: var(--muted); font-size: 11px; font-family: inherit; }
.point-label { fill: var(--text); font-size: 11px; font-weight: 500; }
.chart-point { cursor: pointer; transition: opacity 120ms ease; }
.series-dimmed { opacity: 0.16; }

.code-box {
  padding: 18px 20px;
  display: grid;
  gap: 12px;
}

.code-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}

pre.cmd {
  margin: 0;
  padding: 14px 16px;
  background: var(--surface-muted);
  border: 1px solid var(--border);
  border-radius: 8px;
  font-size: 13px;
  overflow-x: auto;
  line-height: 1.55;
  color: var(--text);
}

dialog {
  border: 1px solid var(--border);
  border-radius: 12px;
  background: var(--surface);
  color: var(--text);
  max-width: 560px;
  width: calc(100% - 32px);
  padding: 0;
  box-shadow: 0 18px 44px rgba(0, 0, 0, 0.24);
}

dialog::backdrop { background: rgba(0, 0, 0, 0.45); }

.dlg-head {
  padding: 16px 20px;
  border-bottom: 1px solid var(--border);
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
}

.dlg-body {
  padding: 18px 20px;
  display: grid;
  gap: 14px;
  font-size: 13.5px;
}

.kv-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}

.kv {
  padding: 10px 12px;
  background: var(--surface-muted);
  border-radius: 8px;
  border: 1px solid var(--border);
}

.kv-k { font-size: 11.5px; color: var(--muted); }
.kv-v { margin-top: 2px; font-weight: 600; word-break: break-word; }

footer {
  border-top: 1px solid var(--border);
  padding: 20px 0 36px;
  color: var(--muted);
  font-size: 12.5px;
  display: flex;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.hidden { display: none !important; }
"""


_SITE_JS = r"""(function () {
  "use strict";

  const state = {
    data: null,
    lang: "all",
    harness: "all",
    view: "table",
    sortKey: "pass_at_1",
    sortAsc: false,
    trendMetric: "pass",
    qsTab: "install",
    theme: "auto"
  };

  function clearEl(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function svgEl(tag, attrs) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        node.setAttribute(k, String(v));
      }
    }
    return node;
  }

  function harnessLabel(harness, transport) {
    if (harness === "claude" && transport === "litellm") return "claude · LiteLLM";
    if (harness === "claude") return "claude";
    return harness || "custom";
  }

  const SERIES_VARS = [
    "var(--series-0)",
    "var(--series-1)",
    "var(--series-2)",
    "var(--series-3)",
    "var(--series-4)",
    "var(--series-5)"
  ];

  function getOrderedConfigIds() {
    const ids = new Set();
    const snap = activeSnapshot();
    if (snap && Array.isArray(snap.entries)) {
      for (const e of snap.entries) ids.add(e.config_id);
    }
    const timeline = (state.data && state.data.timeline) || [];
    for (const s of timeline) {
      if (Array.isArray(s.entries)) {
        for (const e of s.entries) ids.add(e.config_id);
      }
    }
    return Array.from(ids).sort();
  }

  function seriesColor(configId) {
    const ordered = getOrderedConfigIds();
    const idx = ordered.indexOf(configId);
    if (idx < 0) return SERIES_VARS[0];
    return SERIES_VARS[idx % SERIES_VARS.length];
  }

  function drawMarker(parent, harness, x, y, r, color) {
    const strokeAttrs = { fill: color, stroke: "var(--surface)", "stroke-width": 1.5 };
    if (harness === "claude") {
      const d = r + 0.6;
      const pts = x + "," + (y - d) + " " + (x + d) + "," + y + " " + x + "," + (y + d) + " " + (x - d) + "," + y;
      parent.appendChild(svgEl("polygon", Object.assign({ points: pts }, strokeAttrs)));
      return;
    }
    if (harness === "codex") {
      parent.appendChild(svgEl("rect", Object.assign({ x: x - r, y: y - r, width: r * 2, height: r * 2, rx: 1.5 }, strokeAttrs)));
      return;
    }
    parent.appendChild(svgEl("circle", Object.assign({ cx: x, cy: y, r: r }, strokeAttrs)));
  }

  function buildLegendSwatch(harness, color, dash) {
    const sw = svgEl("svg", { width: 22, height: 14, viewBox: "0 0 22 14", "aria-hidden": "true" });
    if (dash) {
      const lineAttrs = { x1: 1, y1: 7, x2: 21, y2: 7, stroke: color, "stroke-width": 2 };
      if (dash !== "none") lineAttrs["stroke-dasharray"] = dash;
      sw.appendChild(svgEl("line", lineAttrs));
    }
    drawMarker(sw, harness, 11, 7, 4.2, color);
    return sw;
  }

  function bindLegendHover(svg, legendItem, configId) {
    const setDim = (active) => {
      svg.querySelectorAll("[data-series]").forEach((node) => {
        if (active && node.getAttribute("data-series") !== configId) {
          node.classList.add("series-dimmed");
        } else {
          node.classList.remove("series-dimmed");
        }
      });
    };
    legendItem.addEventListener("mouseenter", () => setDim(true));
    legendItem.addEventListener("mouseleave", () => setDim(false));
    legendItem.addEventListener("focus", () => setDim(true));
    legendItem.addEventListener("blur", () => setDim(false));
  }

  function resolveVerticalLabels(items, minY, maxY, minGap) {
    const sorted = items.map((it, idx) => Object.assign({}, it, { _origIdx: idx })).sort((a, b) => a.targetY - b.targetY);
    let prev = minY - minGap;
    for (const item of sorted) {
      item.y = Math.max(item.targetY, prev + minGap);
      prev = item.y;
    }
    let next = maxY + minGap;
    for (let i = sorted.length - 1; i >= 0; i -= 1) {
      sorted[i].y = Math.min(sorted[i].y, next - minGap);
      sorted[i].y = Math.max(minY, sorted[i].y);
      next = sorted[i].y;
    }
    const out = new Array(items.length);
    for (const item of sorted) out[item._origIdx] = item.y;
    return out;
  }

  function groupSnapshotConfigs(snapshot) {
    const grouped = new Map();
    for (const entry of snapshot.entries || []) {
      const cid = entry.config_id;
      if (!grouped.has(cid)) {
        grouped.set(cid, {
          id: cid,
          model: entry.model,
          harness: entry.harness,
          harness_label: harnessLabel(entry.harness, entry.harness_transport),
          transport: entry.harness_transport,
          harness_version: entry.harness_version,
          image: entry.harness_image,
          by_lang: {}
        });
      }
      grouped.get(cid).by_lang[entry.language] = entry;
    }
    return Array.from(grouped.values());
  }

  function computeMetric(cfg, lang) {
    if (lang !== "all") {
      const sub = cfg.by_lang[lang];
      if (!sub) return null;
      return {
        config: cfg,
        passed: sub.tasks_passed,
        total: sub.tasks_total,
        pass_at_1: sub.pass_at_1,
        avg_cost_usd: sub.avg_cost_usd,
        cprt_usd: sub.cprt_usd,
        avg_turns: sub.avg_turns,
        median_latency_s: sub.median_latency_s
      };
    }

    const parts = Object.values(cfg.by_lang);
    if (!parts.length) return null;
    if (parts.length === 1) {
      const only = parts[0];
      return {
        config: cfg,
        passed: only.tasks_passed,
        total: only.tasks_total,
        pass_at_1: only.pass_at_1,
        avg_cost_usd: only.avg_cost_usd,
        cprt_usd: only.cprt_usd,
        avg_turns: only.avg_turns,
        median_latency_s: only.median_latency_s
      };
    }

    let total = 0;
    let passed = 0;
    let totalCost = 0;
    let weightedTurns = 0;
    const latencies = [];
    for (const p of parts) {
      total += p.tasks_total;
      passed += p.tasks_passed;
      totalCost += p.avg_cost_usd * p.tasks_total;
      weightedTurns += p.avg_turns * p.tasks_total;
      latencies.push(p.median_latency_s);
    }
    latencies.sort((a, b) => a - b);
    const mid = Math.floor(latencies.length / 2);
    const medianLat = latencies.length % 2 === 1
      ? latencies[mid]
      : (latencies[mid - 1] + latencies[mid]) / 2;

    return {
      config: cfg,
      passed,
      total,
      pass_at_1: total > 0 ? (passed / total) * 100 : 0,
      avg_cost_usd: total > 0 ? totalCost / total : 0,
      cprt_usd: passed > 0 ? totalCost / passed : null,
      avg_turns: total > 0 ? weightedTurns / total : 0,
      median_latency_s: medianLat
    };
  }

  function activeSnapshot() {
    const snaps = (state.data && state.data.snapshots) || [];
    return snaps.length ? snaps[0] : null;
  }

  function filteredRows() {
    const snap = activeSnapshot();
    if (!snap) return [];
    const configs = groupSnapshotConfigs(snap);
    const rows = [];
    for (const cfg of configs) {
      if (state.harness !== "all" && cfg.harness !== state.harness) continue;
      const metric = computeMetric(cfg, state.lang);
      if (metric) rows.push(metric);
    }

    rows.sort((a, b) => {
      const av = a[state.sortKey] ?? Infinity;
      const bv = b[state.sortKey] ?? Infinity;
      if (av !== bv) return state.sortAsc ? av - bv : bv - av;
      return b.pass_at_1 - a.pass_at_1 || a.avg_cost_usd - b.avg_cost_usd;
    });
    return rows;
  }

  function renderMeta(snap) {
    const pkgVer = (state.data && state.data.package_version) || snap.swe_ai_bench_version;
    document.getElementById("package-version-chip").textContent = "v" + pkgVer;
    document.getElementById("snapshot-stamp").textContent =
      snap.sweep_id + " · " + snap.trigger_reason + " · " + snap.created_at.slice(0, 10);

    const hvPairs = Object.entries(snap.harness_versions || {}).map(([k, v]) => k + ": " + v);
    const summary = hvPairs.length ? hvPairs.join(" · ") + " · E2_HIGHCPU_8" : "Machine: E2_HIGHCPU_8";
    document.getElementById("snapshot-versions-summary").textContent = summary;
  }

  function renderKpis(rows, snap) {
    const strip = document.getElementById("kpi-strip");
    clearEl(strip);
    if (!rows.length) {
      const box = el("div", "kpi");
      box.appendChild(el("div", "kpi-label", "No matching configurations"));
      box.appendChild(el("div", "kpi-value", "0 entries"));
      box.appendChild(el("div", "kpi-sub", "Adjust language or harness filter."));
      strip.appendChild(box);
      return;
    }

    const bestPass = rows.reduce((best, r) => (r.pass_at_1 > best.pass_at_1 ? r : best), rows[0]);
    const bestCprt = rows.reduce((best, r) => ((r.cprt_usd ?? Infinity) < (best.cprt_usd ?? Infinity) ? r : best), rows[0]);
    const matchingSuites = (snap.suites || []).filter((s) => state.lang === "all" || s.language === state.lang);
    const taskTotal = matchingSuites.reduce((acc, s) => acc + s.task_count, 0);
    const langText = matchingSuites.map((s) => s.language).join(" & ") || state.lang;

    const cards = [
      {
        label: "Highest Pass@1",
        value: bestPass.pass_at_1.toFixed(1) + "%",
        sub: bestPass.config.model + " (" + bestPass.config.harness_label + ")"
      },
      {
        label: "Lowest Cost / Resolved (CPRT)",
        value: bestCprt.cprt_usd !== null ? "$" + bestCprt.cprt_usd.toFixed(2) : "n/a",
        sub: bestCprt.cprt_usd !== null
          ? bestCprt.config.model + " (" + bestCprt.config.harness_label + ")"
          : "No resolved tasks in active filter"
      },
      {
        label: "Pinned Benchmark Scope",
        value: taskTotal + " tasks · " + langText,
        sub: "Uniform Cloud Build E2_HIGHCPU_8"
      }
    ];

    for (const c of cards) {
      const box = el("div", "kpi");
      box.appendChild(el("div", "kpi-label", c.label));
      box.appendChild(el("div", "kpi-value tabular", c.value));
      box.appendChild(el("div", "kpi-sub", c.sub));
      strip.appendChild(box);
    }
  }

  function renderTable(rows) {
    const tbody = document.getElementById("lb-body");
    clearEl(tbody);

    if (!rows.length) {
      const tr = document.createElement("tr");
      const td = el("td", "muted", "No entries match the current filter.");
      td.colSpan = 6;
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }

    for (const r of rows) {
      const tr = document.createElement("tr");
      tr.tabIndex = 0;
      tr.setAttribute("role", "button");
      tr.setAttribute("aria-label", "Inspect details for " + r.config.model + " on " + r.config.harness_label);

      const tdConfig = document.createElement("td");
      const wrap = el("div", "config-cell");
      wrap.appendChild(el("span", "model-name mono", r.config.model));
      wrap.appendChild(el("span", "harness-pill " + r.config.harness, r.config.harness_label));
      tdConfig.appendChild(wrap);
      tr.appendChild(tdConfig);

      const tdPass = el("td", "tabular");
      const passWrap = el("div", "pass-wrap");
      passWrap.appendChild(el("span", "mono", r.pass_at_1.toFixed(1) + "%"));
      const track = el("span", "bar-track");
      const fill = el("span", "bar-fill " + r.config.harness);
      fill.style.width = Math.max(0, Math.min(100, r.pass_at_1)) + "%";
      track.appendChild(fill);
      passWrap.appendChild(track);
      tdPass.appendChild(passWrap);
      tr.appendChild(tdPass);

      tr.appendChild(el("td", "tabular mono", r.cprt_usd !== null ? "$" + r.cprt_usd.toFixed(2) : "—"));
      tr.appendChild(el("td", "tabular mono", "$" + r.avg_cost_usd.toFixed(2)));
      tr.appendChild(el("td", "tabular mono", r.avg_turns.toFixed(1)));
      tr.appendChild(el("td", "tabular mono", Math.round(r.median_latency_s) + "s"));

      const open = () => openDialog(r);
      tr.addEventListener("click", open);
      tr.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter" || ev.key === " ") {
          ev.preventDefault();
          open();
        }
      });
      tbody.appendChild(tr);
    }
  }

  function renderScatter(rows) {
    const legend = document.getElementById("scatter-legend");
    const svg = document.getElementById("scatter-svg");
    clearEl(legend);
    clearEl(svg);
    const W = 760, H = 360, padL = 56, padR = 36, padT = 30, padB = 46;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;

    if (!rows.length) {
      const msg = svgEl("text", { x: W / 2, y: H / 2, "text-anchor": "middle", class: "axis-text" });
      msg.textContent = "No points match active filters.";
      svg.appendChild(msg);
      return;
    }

    const maxCost = Math.max(0.5, ...rows.map((r) => r.avg_cost_usd * 1.15));
    const minObservedPass = Math.min(...rows.map((r) => r.pass_at_1));
    const minPass = minObservedPass < 50 ? 0 : 50;
    const maxPass = 100;
    const xScale = (v) => padL + (v / maxCost) * plotW;
    const yScale = (v) => padT + plotH - ((v - minPass) / (maxPass - minPass)) * plotH;

    const passStep = minPass === 0 ? 25 : 10;
    for (let p = minPass; p <= 100; p += passStep) {
      const y = yScale(p);
      svg.appendChild(svgEl("line", { x1: padL, y1: y, x2: W - padR, y2: y, class: "grid-line" }));
      const lbl = svgEl("text", { x: padL - 10, y: y + 4, "text-anchor": "end", class: "axis-text" });
      lbl.textContent = p + "%";
      svg.appendChild(lbl);
    }

    for (let c = 0; c <= 4; c += 1) {
      const costVal = (maxCost / 4) * c;
      const x = xScale(costVal);
      svg.appendChild(svgEl("line", { x1: x, y1: padT, x2: x, y2: padT + plotH, class: "grid-line" }));
      const lbl = svgEl("text", { x, y: padT + plotH + 18, "text-anchor": "middle", class: "axis-text" });
      lbl.textContent = "$" + costVal.toFixed(2);
      svg.appendChild(lbl);
    }

    svg.appendChild(svgEl("line", { x1: padL, y1: padT, x2: padL, y2: padT + plotH, class: "axis-line" }));
    svg.appendChild(svgEl("line", { x1: padL, y1: padT + plotH, x2: W - padR, y2: padT + plotH, class: "axis-line" }));

    const xTitle = svgEl("text", { x: padL + plotW / 2, y: H - 8, "text-anchor": "middle", class: "axis-text" });
    xTitle.textContent = "Average Cost per Task (USD) ->";
    svg.appendChild(xTitle);

    const points = rows.map((r) => ({
      row: r,
      cx: xScale(r.avg_cost_usd),
      cy: yScale(r.pass_at_1),
      color: seriesColor(r.config.id),
      labelText: r.config.model + " (" + r.config.harness + ") · $" + r.avg_cost_usd.toFixed(2)
    }));

    const occupied = points.map((pt) => ({ x0: pt.cx - 10, x1: pt.cx + 10, y0: pt.cy - 10, y1: pt.cy + 10 }));
    const sortedForLabel = points.slice().sort((a, b) => a.cx - b.cx || a.cy - b.cy);

    for (const pt of sortedForLabel) {
      const estW = Math.min(230, pt.labelText.length * 6.4 + 10);
      const preferEnd = pt.cx + 12 + estW > W - padR + 12;
      const anchor = preferEnd ? "end" : "start";
      const lx = preferEnd ? Math.min(W - padR + 8, pt.cx - 10) : Math.max(padL + 6, pt.cx + 10);
      const x0 = anchor === "start" ? lx : lx - estW;
      const x1 = anchor === "start" ? lx + estW : lx;

      const stepDir = pt.cy < padT + plotH * 0.45 ? 1 : -1;
      let ly = pt.cy + 4;
      for (let k = 0; k < 14; k += 1) {
        const candY = pt.cy + 4 + k * 19 * stepDir;
        if (candY < padT + 10 || candY > padT + plotH - 8) continue;
        const y0 = candY - 11;
        const y1 = candY + 4;
        const collides = occupied.some((box) => x0 < box.x1 && x1 > box.x0 && y0 < box.y1 && y1 > box.y0);
        if (!collides) {
          ly = candY;
          occupied.push({ x0, x1, y0, y1 });
          break;
        }
      }
      pt.lx = lx;
      pt.ly = ly;
      pt.anchor = anchor;
    }

    for (const pt of points) {
      const r = pt.row;
      const g = svgEl("g", { class: "chart-point", "data-series": r.config.id, tabindex: "0" });
      const titleNode = svgEl("title");
      titleNode.textContent =
        r.config.model + " (" + r.config.harness_label + "): Pass@1 " + r.pass_at_1.toFixed(1) +
        "%, Avg Cost $" + r.avg_cost_usd.toFixed(4) +
        ", CPRT " + (r.cprt_usd !== null ? "$" + r.cprt_usd.toFixed(4) : "n/a") +
        ", " + r.avg_turns.toFixed(1) + " turns, " + Math.round(r.median_latency_s) + "s median";
      g.appendChild(titleNode);

      if (Math.abs(pt.ly - (pt.cy + 4)) > 6) {
        g.appendChild(svgEl("line", { x1: pt.cx, y1: pt.cy, x2: pt.lx, y2: pt.ly - 4, class: "leader-line" }));
      }
      drawMarker(g, r.config.harness, pt.cx, pt.cy, 6.2, pt.color);
      const txt = svgEl("text", { x: pt.lx, y: pt.ly, "text-anchor": pt.anchor, class: "point-label" });
      txt.textContent = pt.labelText;
      g.appendChild(txt);
      g.addEventListener("click", () => openDialog(r));
      svg.appendChild(g);

      const legItem = el("span", "legend-item");
      legItem.tabIndex = 0;
      legItem.appendChild(buildLegendSwatch(r.config.harness, pt.color, null));
      legItem.appendChild(document.createTextNode(r.config.model + " (" + r.config.harness + ")"));
      bindLegendHover(svg, legItem, r.config.id);
      legend.appendChild(legItem);
    }

    const note = el("span", "legend-note", "● agy  ◆ claude  ·  Upper-left = higher Pass@1 at lower cost");
    legend.appendChild(note);
  }

  function renderTrends() {
    const legend = document.getElementById("trend-legend");
    const svg = document.getElementById("trend-svg");
    clearEl(legend);
    clearEl(svg);

    const timeline = (state.data && state.data.timeline) || [];
    if (!timeline.length) return;

    const labels = timeline.map((s) => "v" + s.swe_ai_bench_version + " (" + s.created_at.slice(5, 10) + ")");
    const seriesMap = new Map();
    for (let sIdx = 0; sIdx < timeline.length; sIdx += 1) {
      const snap = timeline[sIdx];
      for (const cfg of groupSnapshotConfigs(snap)) {
        if (state.harness !== "all" && cfg.harness !== state.harness) continue;
        const metric = computeMetric(cfg, state.lang);
        if (!metric) continue;
        if (!seriesMap.has(cfg.id)) {
          seriesMap.set(cfg.id, {
            id: cfg.id,
            model: cfg.model,
            name: cfg.model + " (" + cfg.harness_label + ")",
            shortName: cfg.model + " (" + cfg.harness + ")",
            harness: cfg.harness,
            points: new Array(timeline.length).fill(null)
          });
        }
        const val = state.trendMetric === "pass" ? metric.pass_at_1 : metric.cprt_usd;
        seriesMap.get(cfg.id).points[sIdx] = val;
      }
    }

    const series = Array.from(seriesMap.values()).slice(0, 8);
    const W = 760, H = 280, padL = 56, padR = 260, padT = 22, padB = 38;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;

    const allVals = series.flatMap((s) => s.points.filter((v) => v !== null && Number.isFinite(v)));
    const minY = 0;
    let maxY = state.trendMetric === "pass" ? 100 : 1.0;
    if (state.trendMetric === "cprt" && allVals.length) {
      maxY = Math.max(1.0, Math.ceil(Math.max(...allVals) * 1.2 * 10) / 10);
    }

    const xScale = (i) => (labels.length <= 1 ? padL + plotW * 0.45 : padL + (i / (labels.length - 1)) * plotW);
    const yScale = (v) => padT + plotH - ((v - minY) / (maxY - minY)) * plotH;

    for (let step = 0; step <= 4; step += 1) {
      const val = minY + ((maxY - minY) / 4) * step;
      const y = yScale(val);
      svg.appendChild(svgEl("line", { x1: padL, y1: y, x2: padL + plotW, y2: y, class: "grid-line" }));
      const lbl = svgEl("text", { x: padL - 10, y: y + 4, "text-anchor": "end", class: "axis-text" });
      lbl.textContent = state.trendMetric === "pass" ? val.toFixed(0) + "%" : "$" + val.toFixed(2);
      svg.appendChild(lbl);
    }

    labels.forEach((lab, idx) => {
      const x = xScale(idx);
      const t = svgEl("text", { x, y: padT + plotH + 22, "text-anchor": "middle", class: "axis-text" });
      t.textContent = lab;
      svg.appendChild(t);
    });

    svg.appendChild(svgEl("line", { x1: padL, y1: padT, x2: padL, y2: padT + plotH, class: "axis-line" }));
    svg.appendChild(svgEl("line", { x1: padL, y1: padT + plotH, x2: padL + plotW, y2: padT + plotH, class: "axis-line" }));

    const calloutTargets = [];
    const prepared = [];

    series.forEach((s, idx) => {
      const color = seriesColor(s.id);
      const dash = idx % 3 === 1 ? "5 3" : (idx % 3 === 2 ? "2 3" : "none");

      const item = el("span", "legend-item");
      item.tabIndex = 0;
      item.appendChild(buildLegendSwatch(s.harness, color, timeline.length > 1 ? dash : null));
      item.appendChild(document.createTextNode(s.shortName));
      bindLegendHover(svg, item, s.id);
      legend.appendChild(item);

      const validCoords = [];
      const singleJitter = labels.length <= 1 ? (idx - (series.length - 1) / 2) * 8 : 0;
      s.points.forEach((v, i) => {
        if (v !== null && Number.isFinite(v)) {
          validCoords.push({ x: xScale(i) + singleJitter, y: yScale(v), val: v, snapLabel: labels[i] });
        }
      });

      prepared.push({ series: s, color, dash, validCoords });
      if (validCoords.length) {
        const lastPt = validCoords[validCoords.length - 1];
        calloutTargets.push({ targetY: lastPt.y, prepIdx: prepared.length - 1 });
      }
    });

    const resolvedYs = resolveVerticalLabels(calloutTargets, padT + 10, padT + plotH - 6, 20);
    const labelByPrepIdx = new Map();
    calloutTargets.forEach((ct, i) => { labelByPrepIdx.set(ct.prepIdx, resolvedYs[i]); });

    const labelX = padL + plotW + 28;
    prepared.forEach((p, prepIdx) => {
      const s = p.series;
      const g = svgEl("g", { class: "chart-point", "data-series": s.id });

      if (p.validCoords.length >= 2) {
        const pointsAttr = p.validCoords.map((pt) => pt.x.toFixed(1) + "," + pt.y.toFixed(1)).join(" ");
        const polyAttrs = { points: pointsAttr, fill: "none", stroke: p.color, "stroke-width": 2.2 };
        if (p.dash !== "none") polyAttrs["stroke-dasharray"] = p.dash;
        g.appendChild(svgEl("polyline", polyAttrs));
      }

      for (const pt of p.validCoords) {
        const ptGroup = svgEl("g");
        const tt = svgEl("title");
        const valStr = state.trendMetric === "pass" ? pt.val.toFixed(1) + "%" : "$" + pt.val.toFixed(4);
        tt.textContent = s.name + " @ " + pt.snapLabel + ": " + valStr;
        ptGroup.appendChild(tt);
        drawMarker(ptGroup, s.harness, pt.x, pt.y, 4.8, p.color);
        g.appendChild(ptGroup);
      }

      if (p.validCoords.length && labelByPrepIdx.has(prepIdx)) {
        const lastPt = p.validCoords[p.validCoords.length - 1];
        const calY = labelByPrepIdx.get(prepIdx);
        const valStr = state.trendMetric === "pass" ? lastPt.val.toFixed(0) + "%" : "$" + lastPt.val.toFixed(2);
        g.appendChild(svgEl("line", { x1: lastPt.x + 6, y1: lastPt.y, x2: labelX - 10, y2: calY - 3, class: "leader-line" }));
        drawMarker(g, s.harness, labelX - 4, calY - 3, 3.6, p.color);
        const callout = svgEl("text", { x: labelX + 4, y: calY, class: "point-label" });
        callout.textContent = s.shortName + " · " + valStr;
        g.appendChild(callout);
      }

      svg.appendChild(g);
    });
  }

  function renderQuickstart() {
    const ver = (state.data && state.data.package_version) || "1.8.0";
    const commands = {
      install: {
        caption: "Download verified release wheel/zip from GitHub Releases (Python 3.14+, zero external runtime deps)",
        cmd: "gh release download v" + ver + " --repo cc4i/swe-ai-bench --pattern \"swe_ai_bench-*.whl\"\nuv tool install ./swe_ai_bench-" + ver + "-py3-none-any.whl\nswe-ai-bench --version"
      },
      local: {
        caption: "Run the dual-harness matrix locally inside an isolated worktree",
        cmd: "swe-ai-bench run \\\n  --repo ./target-repo --tasks-dir ./benchmarks/suites/python \\\n  --matrix ./benchmarks/leaderboard-matrix.json \\\n  --isolate-global-config --sandbox-isolation hooks --timeout auto"
      },
      cloud: {
        caption: "Dispatch uniform E2_HIGHCPU_8 Cloud Build shards across Python & Go suites",
        cmd: "swe-ai-bench cloud auth set claude --mode litellm --cloud-project my-gcp-proj\nswe-ai-bench cloud leaderboard-run \\\n  --suite-manifest ./benchmarks/suites.json \\\n  --matrix ./benchmarks/leaderboard-matrix.json \\\n  --litellm-config ./benchmarks/litellm-models.yaml \\\n  --cloud-project my-gcp-proj --cloud-bucket my-bench-bucket"
      }
    };
    const entry = commands[state.qsTab] || commands.install;
    document.getElementById("qs-caption").textContent = entry.caption;
    document.getElementById("qs-code").textContent = entry.cmd;
  }

  function openDialog(row) {
    const dlg = document.getElementById("detail-dialog");
    document.getElementById("dlg-title").textContent = row.config.model + " (" + row.config.harness_label + ")";
    document.getElementById("dlg-subtitle").textContent = row.config.harness_version + " · " + row.config.transport;

    const body = document.getElementById("dlg-body");
    clearEl(body);

    const grid = el("div", "kv-grid");
    const langs = Object.keys(row.config.by_lang).sort();
    for (const lang of langs) {
      const sub = row.config.by_lang[lang];
      const titleLang = lang.toUpperCase();
      const pairs = [
        [titleLang + " Pass@1", sub.pass_at_1.toFixed(1) + "% (" + sub.tasks_passed + "/" + sub.tasks_total + ")"],
        [
          titleLang + " CPRT",
          (sub.cprt_usd !== null ? "$" + sub.cprt_usd.toFixed(2) : "—") + " (avg $" + sub.avg_cost_usd.toFixed(2) + ")"
        ],
        [
          titleLang + " Failures",
          Object.entries(sub.failure_counts || {}).map(([k, v]) => k + ":" + v).join(", ") || "none"
        ],
        [titleLang + " Latency & Turns", Math.round(sub.median_latency_s) + "s · " + sub.avg_turns.toFixed(1) + " turns"]
      ];
      for (const [k, v] of pairs) {
        const box = el("div", "kv");
        box.appendChild(el("div", "kv-k", k));
        box.appendChild(el("div", "kv-v mono", v));
        grid.appendChild(box);
      }
    }
    body.appendChild(grid);

    const imgBox = el("div", "kv");
    imgBox.appendChild(el("div", "kv-k", "Scrubbed Image Digest"));
    imgBox.appendChild(el("div", "kv-v mono", row.config.image));
    body.appendChild(imgBox);

    dlg.showModal();
  }

  function renderAll() {
    const snap = activeSnapshot();
    if (!snap) return;
    renderMeta(snap);
    const rows = filteredRows();
    renderKpis(rows, snap);
    renderTable(rows);
    renderScatter(rows);
    renderTrends();
    renderQuickstart();
  }

  function bindEvents() {
    document.querySelectorAll("[data-lang]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.lang = btn.dataset.lang;
        document.querySelectorAll("[data-lang]").forEach((b) => b.setAttribute("aria-pressed", String(b === btn)));
        renderAll();
      });
    });

    document.querySelectorAll("[data-harness]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.harness = btn.dataset.harness;
        document.querySelectorAll("[data-harness]").forEach((b) => b.setAttribute("aria-pressed", String(b === btn)));
        renderAll();
      });
    });

    document.querySelectorAll("[data-view]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.view = btn.dataset.view;
        document.querySelectorAll("[data-view]").forEach((b) => b.setAttribute("aria-pressed", String(b === btn)));
        document.getElementById("table-view").classList.toggle("hidden", state.view !== "table");
        document.getElementById("scatter-view").classList.toggle("hidden", state.view !== "scatter");
      });
    });

    document.querySelectorAll("[data-sort]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const k = btn.dataset.sort;
        if (state.sortKey === k) {
          state.sortAsc = !state.sortAsc;
        } else {
          state.sortKey = k;
          state.sortAsc = k !== "pass_at_1";
        }
        document.querySelectorAll("th").forEach((th) => th.removeAttribute("aria-sort"));
        btn.closest("th").setAttribute("aria-sort", state.sortAsc ? "ascending" : "descending");
        renderAll();
      });
    });

    document.querySelectorAll("[data-trend]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.trendMetric = btn.dataset.trend;
        document.querySelectorAll("[data-trend]").forEach((b) => b.setAttribute("aria-pressed", String(b === btn)));
        renderTrends();
      });
    });

    document.querySelectorAll("[data-qs]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.qsTab = btn.dataset.qs;
        document.querySelectorAll("[data-qs]").forEach((b) => b.setAttribute("aria-selected", String(b === btn)));
        renderQuickstart();
      });
    });

    document.getElementById("copy-cmd").addEventListener("click", async () => {
      const text = document.getElementById("qs-code").textContent;
      const btn = document.getElementById("copy-cmd");
      try {
        await navigator.clipboard.writeText(text);
        btn.textContent = "Copied";
      } catch (_err) {
        btn.textContent = "Select manually";
      }
      setTimeout(() => { btn.textContent = "Copy command"; }, 1200);
    });

    document.getElementById("theme-toggle").addEventListener("click", () => {
      const order = ["auto", "light", "dark"];
      state.theme = order[(order.indexOf(state.theme) + 1) % order.length];
      const rootEl = document.documentElement;
      if (state.theme === "auto") {
        rootEl.removeAttribute("data-theme");
        document.getElementById("theme-toggle").textContent = "Theme: Auto";
      } else {
        rootEl.setAttribute("data-theme", state.theme);
        document.getElementById("theme-toggle").textContent = "Theme: " + (state.theme === "dark" ? "Dark" : "Light");
      }
    });

    const dlg = document.getElementById("detail-dialog");
    document.getElementById("dlg-close").addEventListener("click", () => dlg.close());
    dlg.addEventListener("click", (ev) => {
      if (ev.target === dlg) dlg.close();
    });
  }

  async function init() {
    bindEvents();
    if (window.__SWE_AI_BENCH_BOOTSTRAP__) {
      state.data = window.__SWE_AI_BENCH_BOOTSTRAP__;
      renderAll();
      return;
    }
    try {
      const resp = await fetch("data/index.json");
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      state.data = await resp.json();
      renderAll();
    } catch (_err) {
      document.getElementById("snapshot-stamp").textContent = "Failed to load leaderboard data";
    }
  }

  init();
})();
"""


def build_site(
    *,
    snapshots_dir: Path,
    output_dir: Path,
    title: str = DEFAULT_SITE_TITLE,
) -> SiteBuildResult:
    """Validate LeaderboardSnapshot files and emit a static GitHub Pages directory."""
    if os.path.islink(output_dir):
        raise SiteBuildError(f"Refusing symlink output directory: {output_dir}")

    snapshots = _load_snapshots(snapshots_dir)
    newest_first = sorted(snapshots, key=lambda s: (s.created_at, s.sweep_id), reverse=True)
    oldest_first = list(reversed(newest_first))
    latest_sweep_id = newest_first[0].sweep_id

    output_dir.mkdir(parents=True, exist_ok=True)
    assets_dir = output_dir / "assets"
    data_dir = output_dir / "data"
    snaps_out_dir = data_dir / "snapshots"
    assets_dir.mkdir(parents=True, exist_ok=True)
    snaps_out_dir.mkdir(parents=True, exist_ok=True)

    for snap in newest_first:
        snap_payload = snap.to_dict()
        (snaps_out_dir / f"{snap.sweep_id}.json").write_text(
            json.dumps(snap_payload, indent=2) + "\n",
            encoding="utf-8",
        )

    index_payload: dict[str, Any] = {
        "schema_version": "1",
        "title": title.strip() or DEFAULT_SITE_TITLE,
        "package_version": __version__,
        "latest_sweep_id": latest_sweep_id,
        "snapshots": [asdict(s) for s in newest_first],
        "timeline": [asdict(s) for s in oldest_first],
    }

    (data_dir / "index.json").write_text(
        json.dumps(index_payload, indent=2) + "\n",
        encoding="utf-8",
    )
    (data_dir / "bootstrap.js").write_text(
        f"window.__SWE_AI_BENCH_BOOTSTRAP__ = {_safe_json_for_js(index_payload)};\n",
        encoding="utf-8",
    )
    (assets_dir / "site.css").write_text(_SITE_CSS, encoding="utf-8")
    (assets_dir / "site.js").write_text(_SITE_JS, encoding="utf-8")
    (output_dir / "index.html").write_text(_render_index_html(title), encoding="utf-8")

    return SiteBuildResult(
        output_dir=output_dir,
        snapshot_count=len(newest_first),
        latest_sweep_id=latest_sweep_id,
    )
