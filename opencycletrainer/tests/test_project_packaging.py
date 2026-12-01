from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_BUILD_TIMEOUT_S = 60
_REQUIRES_SCRIPT = "from setuptools import build_meta; print(build_meta.get_requires_for_build_editable())"


@pytest.mark.skipif(not hasattr(os, "symlink") or sys.platform == "win32", reason="needs POSIX symlinks")
def test_building_the_project_ignores_folders_outside_its_packages(tmp_path):
    """Build output can link far outside the repository (a Flatpak build folder links to /),
    so building the project must not walk into it."""
    shutil.copy(_REPO_ROOT / "pyproject.toml", tmp_path / "pyproject.toml")
    shutil.copy(_REPO_ROOT / "README.md", tmp_path / "README.md")
    (tmp_path / "opencycletrainer").symlink_to(_REPO_ROOT / "opencycletrainer", target_is_directory=True)
    (tmp_path / "build" / "linux" / "app" / "var").mkdir(parents=True)
    (tmp_path / "build" / "linux" / "app" / "var" / "root").symlink_to("/", target_is_directory=True)

    result = subprocess.run(
        [sys.executable, "-c", _REQUIRES_SCRIPT],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=_BUILD_TIMEOUT_S,
    )

    assert result.returncode == 0, result.stderr
