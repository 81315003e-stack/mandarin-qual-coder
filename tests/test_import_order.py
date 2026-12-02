"""每個模組都要能在全新的 Python 程序中單獨匯入（防止循環匯入只在特定匯入順序下才爆）。"""

from __future__ import annotations

import pkgutil
import subprocess
import sys
from pathlib import Path

import pytest

import qualcoder

SRC = Path(qualcoder.__file__).resolve().parent.parent
MODULES = sorted(
    m.name
    for m in pkgutil.walk_packages(qualcoder.__path__, prefix="qualcoder.")
)


@pytest.mark.parametrize("module_name", MODULES)
def test_module_imports_in_fresh_process(module_name: str) -> None:
    proc = subprocess.run(
        [sys.executable, "-c", f"import {module_name}"],
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(SRC), "PATH": ""},
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
