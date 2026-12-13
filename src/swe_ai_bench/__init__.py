"""swe-ai-bench: Universal Automated SWE AI Benchmark Harness."""

from __future__ import annotations

import importlib.metadata
from pathlib import Path
import tomllib


def _resolve_version(*, module_file: str | Path = __file__) -> str:
    """Resolve package version from checkout pyproject.toml with wheel metadata fallback."""
    resolved = Path(module_file).resolve()
    if len(resolved.parents) > 2:
        pyproject = resolved.parents[2] / "pyproject.toml"
        if pyproject.is_file():
            try:
                data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            except (OSError, tomllib.TOMLDecodeError):
                data = {}
            project = data.get("project")
            if (
                isinstance(project, dict)
                and project.get("name") == "swe-ai-bench"
                and isinstance(project.get("version"), str)
                and project["version"].strip()
            ):
                return project["version"].strip()
    try:
        return importlib.metadata.version("swe-ai-bench")
    except importlib.metadata.PackageNotFoundError:
        return "0.0.0"


__version__: str = _resolve_version()
