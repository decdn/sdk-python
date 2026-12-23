"""Helpers for the script tests: running a script without tools, and shimmed tools.

`shim(name, body)` puts an executable `name` in `bin_dir`; each shim appends
`<name> <args>` to `$SHIM_LOG` before its body runs.
"""

import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
# Resolved before a gate empties PATH.
BASH = shutil.which("bash") or "/bin/bash"
FIRST_TOOL_CHECK = "git not found on PATH"

Shim = Callable[[str, str], Path]


def gate(
    script: str, home: Path, *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run `scripts/<script>` with a PATH that holds no tool at all."""
    return subprocess.run(
        [BASH, str(ROOT / "scripts" / script), *args],
        cwd=home,
        env={"HOME": str(home), "PATH": str(home / "no-tools"), **(env or {})},
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture
def bin_dir(tmp_path: Path) -> Path:
    path = tmp_path / "bin"
    path.mkdir()
    return path


@pytest.fixture
def shim(bin_dir: Path) -> Shim:
    """Write an executable fake `name` onto the fixture PATH; it logs its call, then runs `body`."""

    def write(name: str, body: str) -> Path:
        path = bin_dir / name
        path.write_text(f'#!/usr/bin/env bash\nset -euo pipefail\necho "{name} $*" >> "$SHIM_LOG"\n{body}')
        path.chmod(0o755)
        return path

    return write
