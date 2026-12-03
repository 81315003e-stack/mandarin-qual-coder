"""Tests for Windows launcher (start_windows.bat + scripts/launch_windows.py) and line endings."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
BAT_PATH = REPO_ROOT / "start_windows.bat"
MAC_PATH = REPO_ROOT / "start_mac.command"
GITATTRIBUTES_PATH = REPO_ROOT / ".gitattributes"
LAUNCHER_PY_PATH = REPO_ROOT / "scripts" / "launch_windows.py"


def _load_launcher_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("launch_windows", LAUNCHER_PY_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["launch_windows"] = module
    spec.loader.exec_module(module)
    return module


# ── start_windows.bat & line endings ─────────────────────────────────────────


def test_start_windows_bat_is_ascii_only_with_crlf_everywhere() -> None:
    raw = BAT_PATH.read_bytes()
    assert raw, "start_windows.bat should not be empty"

    # ASCII only
    non_ascii = [b for b in raw if b >= 128]
    assert non_ascii == [], f"start_windows.bat must be ASCII-only, found bytes: {non_ascii[:10]}"
    raw.decode("ascii")

    # Every newline is CRLF: no standalone LF and no standalone CR
    assert b"\r\n" in raw
    stripped = raw.replace(b"\r\n", b"")
    assert b"\n" not in stripped, "Found bare LF (\\n) in start_windows.bat"
    assert b"\r" not in stripped, "Found bare CR (\\r) in start_windows.bat"


def test_start_windows_bat_structure_and_safety() -> None:
    text = BAT_PATH.read_bytes().decode("ascii")
    lines = text.splitlines()

    # Must strictly check Python 3.12 (also verified by test_review_fixes.py)
    assert "sys.version_info[:2] == (3, 12)" in text
    assert "py -3.12" in text

    # Must delegate to scripts\launch_windows.py
    assert r'scripts\launch_windows.py' in text

    # No echo line may contain ASCII '(' or ')' (prevents cmd.exe block parse errors)
    for idx, line in enumerate(lines, start=1):
        stripped = line.strip()
        if stripped.lower().startswith("echo") and (
            len(stripped) == 4 or stripped[4] in (" ", ".", "\t")
        ):
            assert "(" not in stripped, f"Line {idx} echo contains '(': {line}"
            assert ")" not in stripped, f"Line {idx} echo contains ')': {line}"

    # Missing-Python branch opens download page and pauses
    no_py_idx = next(i for i, l in enumerate(lines) if l.strip().lower() == ":no_python")
    next_label_idx = next(
        (i for i in range(no_py_idx + 1, len(lines)) if lines[i].strip().startswith(":")),
        len(lines),
    )
    no_py_block = "\n".join(lines[no_py_idx:next_label_idx])
    assert 'start "" https://www.python.org/downloads/windows/' in no_py_block
    assert "pause" in no_py_block.lower()


def test_start_mac_command_remains_lf_only() -> None:
    raw = MAC_PATH.read_bytes()
    assert b"\n" in raw
    assert b"\r" not in raw, "start_mac.command must remain LF-only"


def test_gitattributes_protects_launcher_line_endings() -> None:
    content = GITATTRIBUTES_PATH.read_text(encoding="utf-8")
    assert "*.bat -text" in content
    assert "*.command text eol=lf" in content
    assert "*.sh text eol=lf" in content


# ── scripts/launch_windows.py unit tests ─────────────────────────────────────


def test_get_venv_python_resolves_windows_and_posix() -> None:
    launcher = _load_launcher_module()
    root = Path("/tmp/sample-repo")
    assert launcher.get_venv_python(root, platform_name="nt") == root / ".venv" / "Scripts" / "python.exe"
    assert launcher.get_venv_python(root, platform_name="posix") == root / ".venv" / "bin" / "python"


def test_launch_creates_venv_installs_and_runs_streamlit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    launcher = _load_launcher_module()
    repo = tmp_path / "qual-coder"
    repo.mkdir()
    (repo / "app.py").write_text("# dummy app\n", encoding="utf-8")
    (repo / "src").mkdir()

    calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        assert isinstance(cmd, list)
        assert not kwargs.get("shell", False)
        calls.append((cmd, kwargs))
        return SimpleNamespace(returncode=0)

    pauses: list[str] = []
    exit_code = launcher.launch(
        repo_root=repo,
        python_executable=r"C:\Python312\python.exe",
        platform_name="nt",
        run_cmd=fake_run,
        input_fn=lambda prompt: pauses.append(prompt),
        base_env={"SYSTEMROOT": r"C:\Windows"},
        python_version="3.12.7",
    )

    assert exit_code == 0
    assert pauses == []
    assert len(calls) == 4

    expected_venv_python = str(repo.resolve() / ".venv" / "Scripts" / "python.exe")

    # 1. Create venv
    assert calls[0][0] == [r"C:\Python312\python.exe", "-m", "venv", str(repo.resolve() / ".venv")]
    assert calls[0][1]["cwd"] == str(repo.resolve())

    # 2. Upgrade pip via -m pip
    assert calls[1][0] == [expected_venv_python, "-m", "pip", "install", "--upgrade", "pip"]
    assert calls[1][1]["cwd"] == str(repo.resolve())

    # 3. Editable install via -m pip
    assert calls[2][0] == [expected_venv_python, "-m", "pip", "install", "-e", str(repo.resolve())]
    assert calls[2][1]["cwd"] == str(repo.resolve())

    # 4. Run streamlit via -m streamlit with absolute app.py path & PYTHONPATH
    assert calls[3][0] == [
        expected_venv_python,
        "-m",
        "streamlit",
        "run",
        str(repo.resolve() / "app.py"),
        "--server.headless",
        "false",
    ]
    assert calls[3][1]["cwd"] == str(repo.resolve())
    assert calls[3][1]["env"]["PYTHONPATH"] == str(repo.resolve() / "src")
    assert calls[3][1]["env"]["SYSTEMROOT"] == r"C:\Windows"

    out = capsys.readouterr().out
    assert "偵測到 Python：Python 3.12.7" in out
    assert "首次啟動" in out
    assert "1–2 分鐘" in out
    assert "http://localhost:8501" in out
    assert "Ctrl+C" in out


def test_launch_skips_venv_creation_when_already_exists(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    launcher = _load_launcher_module()
    repo = tmp_path / "qual-coder"
    venv_py = repo / ".venv" / "Scripts" / "python.exe"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_text("", encoding="utf-8")

    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        calls.append(cmd)
        return SimpleNamespace(returncode=0)

    exit_code = launcher.launch(
        repo_root=repo,
        python_executable="python",
        platform_name="nt",
        run_cmd=fake_run,
        input_fn=lambda _: None,
        base_env={},
    )

    assert exit_code == 0
    assert len(calls) == 3
    assert all("-m" in c and "venv" not in c for c in calls)
    assert calls[0][1:3] == ["-m", "pip"]
    assert calls[1][1:3] == ["-m", "pip"]
    assert calls[2][1:3] == ["-m", "streamlit"]

    out = capsys.readouterr().out
    assert "首次啟動" not in out


def test_launch_failure_shows_chinese_help_and_pauses(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    launcher = _load_launcher_module()
    repo = tmp_path / "qual-coder"
    venv_py = repo / ".venv" / "Scripts" / "python.exe"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_text("", encoding="utf-8")

    def fake_run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        # Succeed on pip upgrade, fail on pip install -e
        if "-e" in cmd:
            return SimpleNamespace(returncode=2)
        return SimpleNamespace(returncode=0)

    pauses: list[str] = []
    exit_code = launcher.launch(
        repo_root=repo,
        python_executable="python",
        platform_name="nt",
        run_cmd=fake_run,
        input_fn=lambda prompt: pauses.append(prompt),
        base_env={},
    )

    assert exit_code == 2
    assert pauses == ["按 Enter 關閉視窗…"]

    out = capsys.readouterr().out
    assert "啟動失敗" in out
    assert "安裝專案套件" in out
    assert "網路" in out
    assert "防毒軟體" in out
    assert "OneDrive" in out
    assert "請把這個視窗截圖給協助你的人" in out


def test_launch_oserror_handled_with_chinese_help(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    launcher = _load_launcher_module()
    repo = tmp_path / "qual-coder"
    repo.mkdir()

    def fake_run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        raise FileNotFoundError("python not found")

    pauses: list[str] = []
    exit_code = launcher.launch(
        repo_root=repo,
        python_executable="missing-python",
        platform_name="nt",
        run_cmd=fake_run,
        input_fn=lambda prompt: pauses.append(prompt),
        base_env={},
    )

    assert exit_code != 0
    assert pauses == ["按 Enter 關閉視窗…"]
    out = capsys.readouterr().out
    assert "建立本機虛擬環境" in out
    assert "請把這個視窗截圖給協助你的人" in out


def test_launch_keyboard_interrupt_exits_cleanly_without_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    launcher = _load_launcher_module()
    repo = tmp_path / "qual-coder"
    venv_py = repo / ".venv" / "Scripts" / "python.exe"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_text("", encoding="utf-8")

    def fake_run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        if "streamlit" in cmd:
            raise KeyboardInterrupt
        return SimpleNamespace(returncode=0)

    pauses: list[str] = []
    exit_code = launcher.launch(
        repo_root=repo,
        python_executable="python",
        platform_name="nt",
        run_cmd=fake_run,
        input_fn=lambda prompt: pauses.append(prompt),
        base_env={},
    )

    assert exit_code == 0
    assert pauses == []
    out = capsys.readouterr().out
    assert "啟動失敗" not in out
    assert "截圖" not in out
    assert "已正常關閉" in out


def test_launch_handles_paths_with_spaces_and_chinese(tmp_path: Path) -> None:
    launcher = _load_launcher_module()
    repo = tmp_path / "我的 質性研究 (2026)" / "qual coder 中文目錄"
    repo.mkdir(parents=True)
    (repo / "app.py").write_text("# app\n", encoding="utf-8")
    (repo / "src").mkdir()

    calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        assert isinstance(cmd, list)
        assert not kwargs.get("shell", False)
        calls.append((cmd, kwargs))
        return SimpleNamespace(returncode=0)

    exit_code = launcher.launch(
        repo_root=repo,
        python_executable="/usr/local/bin/python 3.12",
        platform_name="nt",
        run_cmd=fake_run,
        input_fn=lambda _: None,
        base_env={},
    )

    assert exit_code == 0
    assert len(calls) == 4
    resolved_repo = repo.resolve()
    expected_venv_py = str(resolved_repo / ".venv" / "Scripts" / "python.exe")

    assert calls[0][0] == ["/usr/local/bin/python 3.12", "-m", "venv", str(resolved_repo / ".venv")]
    assert calls[2][0] == [expected_venv_py, "-m", "pip", "install", "-e", str(resolved_repo)]
    assert calls[3][0] == [
        expected_venv_py,
        "-m",
        "streamlit",
        "run",
        str(resolved_repo / "app.py"),
        "--server.headless",
        "false",
    ]
    assert calls[3][1]["cwd"] == str(resolved_repo)
    assert calls[3][1]["env"]["PYTHONPATH"] == str(resolved_repo / "src")
    assert Path(calls[3][0][4]).is_absolute()


def test_launch_pip_upgrade_failure_is_not_fatal(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    launcher = _load_launcher_module()
    repo = tmp_path / "qual-coder"
    venv_py = repo / ".venv" / "Scripts" / "python.exe"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_text("", encoding="utf-8")
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        calls.append(cmd)
        return SimpleNamespace(returncode=1 if "--upgrade" in cmd else 0)

    exit_code = launcher.launch(
        repo_root=repo, python_executable="python", platform_name="nt",
        run_cmd=fake_run, input_fn=lambda p: None, base_env={},
    )
    assert exit_code == 0
    assert any("streamlit" in c for c in calls)
    assert (repo / ".venv" / ".qualcoder_installed").exists()
    assert "啟動失敗" not in capsys.readouterr().out


def test_launch_offline_after_successful_install_still_starts(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    launcher = _load_launcher_module()
    repo = tmp_path / "qual-coder"
    venv_py = repo / ".venv" / "Scripts" / "python.exe"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_text("", encoding="utf-8")
    (repo / ".venv" / ".qualcoder_installed").write_text("ok\n", encoding="utf-8")
    calls: list[list[str]] = []
    pauses: list[str] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        calls.append(cmd)
        return SimpleNamespace(returncode=1 if "pip" in cmd else 0)

    exit_code = launcher.launch(
        repo_root=repo, python_executable="python", platform_name="nt",
        run_cmd=fake_run, input_fn=lambda p: pauses.append(p), base_env={},
    )
    assert exit_code == 0
    assert pauses == []
    assert "streamlit" in calls[-1]
    assert "上次安裝好的版本" in capsys.readouterr().out
