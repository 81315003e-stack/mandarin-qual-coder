"""qual-coder Windows 啟動腳本（僅使用 Python 標準函式庫）。

由 start_windows.bat 在偵測到系統 Python 3.12 後呼叫，負責：
1. 顯示繁體中文進度說明
2. 首次啟動時建立 .venv 虛擬環境
3. 透過 python -m pip 更新 pip 並以 editable 模式安裝專案套件
4. 設定 PYTHONPATH 並以 python -m streamlit 啟動 qual-coder
5. 任一步驟失敗時提供中文排錯提示與截圖指引，避免視窗瞬間關閉
"""

from __future__ import annotations

import os
import platform
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

# Ctrl+C 常見結束代碼：POSIX (130)、Windows STATUS_CONTROL_C_EXIT (0xC000013A / 有號整數)
_CTRL_C_EXIT_CODES = frozenset({130, 0xC000013A, -1073741510})


def configure_utf8_stdio() -> None:
    """將 stdout 與 stderr 重新設定為 UTF-8，確保中文訊息在 Windows 終端機正常顯示。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def default_repo_root() -> Path:
    """回傳專案根目錄的絕對路徑。"""
    return Path(__file__).resolve().parents[1]


def get_venv_python(repo_root: Path, platform_name: str | None = None) -> Path:
    """回傳本機虛擬環境 `.venv` 內的 Python 執行檔路徑。"""
    effective_os = os.name if platform_name is None else platform_name
    if effective_os == "nt":
        return repo_root / ".venv" / "Scripts" / "python.exe"
    return repo_root / ".venv" / "bin" / "python"


def _pause_before_exit(input_fn: Callable[[str], Any]) -> None:
    try:
        input_fn("按 Enter 關閉視窗…")
    except (EOFError, KeyboardInterrupt):
        pass


def _print_failure_help(step_name: str, detail: str) -> None:
    print()
    print("=" * 50)
    print(f"[啟動失敗] 步驟「{step_name}」發生錯誤（{detail}）")
    print("=" * 50)
    print("常見可能原因：")
    print("  1. 網路連線不穩定，或被學校／公司防火牆阻擋（安裝套件需要網路）。")
    print("  2. 防毒軟體（如 Windows Defender 等）誤判或暫時封鎖執行檔。")
    print("  3. 專案資料夾放在 OneDrive、Google Drive 等雲端同步目錄中，導致檔案被鎖定。")
    print("     建議將資料夾移到本機路徑（例如 C:\\qual-coder）後再試一次。")
    print()
    print("請把這個視窗截圖給協助你的人。")
    print()


def _run_step(
    *,
    step_name: str,
    cmd: Sequence[str],
    cwd: Path,
    run_cmd: Callable[..., Any],
    env: Mapping[str, str] | None = None,
    allow_ctrl_c_exit: bool = False,
) -> tuple[bool, int, str]:
    """執行單一子程序步驟，回傳 (是否成功, 結束代碼, 錯誤說明)。"""
    kwargs: dict[str, Any] = {"cwd": str(cwd)}
    if env is not None:
        kwargs["env"] = dict(env)

    try:
        result = run_cmd(list(cmd), **kwargs)
    except OSError as exc:
        return False, 1, f"無法執行程式：{exc}"
    except subprocess.SubprocessError as exc:
        return False, 1, f"執行程序異常：{exc}"

    returncode = int(getattr(result, "returncode", 0))
    if returncode == 0:
        return True, 0, ""
    if allow_ctrl_c_exit and returncode in _CTRL_C_EXIT_CODES:
        return True, 0, ""
    return False, returncode, f"結束代碼 {returncode}"


def launch(
    *,
    repo_root: Path | None = None,
    python_executable: str | None = None,
    platform_name: str | None = None,
    run_cmd: Callable[..., Any] = subprocess.run,
    input_fn: Callable[[str], Any] = input,
    base_env: Mapping[str, str] | None = None,
    python_version: str | None = None,
) -> int:
    """執行 Windows 啟動流程並回傳結束代碼。"""
    root = (repo_root if repo_root is not None else default_repo_root()).resolve()
    host_python = python_executable if python_executable is not None else sys.executable
    py_ver = python_version if python_version is not None else platform.python_version()
    venv_dir = root / ".venv"
    venv_python = get_venv_python(root, platform_name=platform_name)
    src_dir = root / "src"
    app_py = root / "app.py"
    # 首次安裝成功後留下的記號；之後若離線安裝失敗，仍可用既有環境啟動
    install_marker = venv_dir / ".qualcoder_installed"

    print("==================================================")
    print("  qual-coder｜質性文本分析工具（Windows 啟動器）")
    print("==================================================")
    print()
    print(f"偵測到 Python：Python {py_ver}")

    try:
        # 1. 建立虛擬環境 .venv（僅在不存在時建立）
        if not venv_python.exists():
            print("首次啟動：正在建立本機虛擬環境（.venv）...")
            ok, code, detail = _run_step(
                step_name="建立本機虛擬環境（.venv）",
                cmd=[str(host_python), "-m", "venv", str(venv_dir)],
                cwd=root,
                run_cmd=run_cmd,
            )
            if not ok:
                _print_failure_help("建立本機虛擬環境（.venv）", detail)
                _pause_before_exit(input_fn)
                return code

        # 2. 更新 pip 並安裝專案相依套件
        print("正在確認與安裝套件（首次需要 1–2 分鐘，請稍候）...")
        ok, _code, detail = _run_step(
            step_name="更新 pip",
            cmd=[str(venv_python), "-m", "pip", "install", "--upgrade", "pip"],
            cwd=root,
            run_cmd=run_cmd,
        )
        if not ok:
            # 更新 pip 失敗（例如沒有網路）不影響使用，繼續下一步
            print(f"（提醒：更新 pip 沒有成功，{detail}；不影響使用，繼續進行。）")

        ok, code, detail = _run_step(
            step_name="安裝專案套件",
            cmd=[str(venv_python), "-m", "pip", "install", "-e", str(root)],
            cwd=root,
            run_cmd=run_cmd,
        )
        if ok:
            try:
                install_marker.write_text("ok\n", encoding="utf-8")
            except OSError:
                pass
        elif install_marker.exists():
            # 之前已經安裝成功過（例如這次離線），仍可用既有環境啟動
            print(f"（提醒：這次無法確認套件更新，{detail}；將使用上次安裝好的版本啟動。）")
        else:
            _print_failure_help("安裝專案套件", detail)
            _pause_before_exit(input_fn)
            return code

        # 3. 啟動 Streamlit 介面
        print()
        print("正在啟動 qual-coder，瀏覽器將自動開啟 http://localhost:8501 ...")
        print("（要關閉工具時，直接關閉此視窗或按 Ctrl+C 即可）")
        print()

        streamlit_env = dict(os.environ if base_env is None else base_env)
        streamlit_env["PYTHONPATH"] = str(src_dir)

        ok, code, detail = _run_step(
            step_name="啟動 qual-coder 介面",
            cmd=[
                str(venv_python),
                "-m",
                "streamlit",
                "run",
                str(app_py),
                "--server.headless",
                "false",
            ],
            cwd=root,
            env=streamlit_env,
            run_cmd=run_cmd,
            allow_ctrl_c_exit=True,
        )
        if not ok:
            _print_failure_help("啟動 qual-coder 介面", detail)
            _pause_before_exit(input_fn)
            return code

    except KeyboardInterrupt:
        print()
        print("已收到中斷指令，qual-coder 已正常關閉。")
        return 0

    print()
    print("qual-coder 已正常關閉。")
    return 0


def main() -> int:
    configure_utf8_stdio()
    return launch()


if __name__ == "__main__":
    raise SystemExit(main())
