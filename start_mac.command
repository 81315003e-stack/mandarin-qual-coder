#!/bin/bash
# qual-coder macOS 一鍵啟動腳本（雙擊即可執行）
set -u

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR" || exit 1

echo "=================================================="
echo "  qual-coder｜質性文本分析工具（macOS 啟動器）"
echo "=================================================="
echo ""

# 1. 尋找 Python 3.12（與 pyproject.toml requires-python=">=3.12,<3.13" 一致）
PYTHON_BIN=""
for candidate in python3.12 /opt/homebrew/bin/python3.12 /usr/local/bin/python3.12 python3; do
  if command -v "$candidate" >/dev/null 2>&1; then
    VER_OK=$("$candidate" -c 'import sys; print("1" if sys.version_info[:2] == (3, 12) else "0")' 2>/dev/null)
    if [ "$VER_OK" = "1" ]; then
      PYTHON_BIN="$candidate"
      break
    fi
  fi
done

if [ -z "$PYTHON_BIN" ]; then
  echo "[找不到 Python 3.12]"
  echo ""
  echo "本工具目前需要 Python 3.12（不支援 3.11 以下或 3.13 以上）。"
  echo "請先前往 Python 官方網站下載並安裝 Python 3.12："
  echo "  https://www.python.org/downloads/macos/"
  echo ""
  echo "安裝完成後，再雙擊一次 start_mac.command 即可。"
  read -r -p "按 Enter 鍵結束..."
  exit 1
fi

echo "偵測到 Python：$("$PYTHON_BIN" --version)"

# 2. 建立虛擬環境 .venv
if [ ! -d ".venv" ]; then
  echo "首次啟動：正在建立本機虛擬環境 (.venv)..."
  "$PYTHON_BIN" -m venv .venv || {
    echo "建立 .venv 失敗，請確認 Python 3.12 已正確安裝。"
    read -r -p "按 Enter 鍵結束..."
    exit 1
  }
fi

# 3. 處理 macOS 可能把 venv .pth 標記成 hidden 的問題（失敗也不中斷；app.py 亦有 sys.path 後備）
if command -v chflags >/dev/null 2>&1; then
  find .venv -name "*.pth" -exec chflags nohidden {} + 2>/dev/null || true
fi

# 4. 安裝相依套件（editable mode）
echo "正在確認與安裝套件（首次需要 1–2 分鐘，請稍候）..."
.venv/bin/python -m pip install --upgrade pip >/dev/null 2>&1 || true
.venv/bin/pip install -e . || {
  echo "套件安裝失敗，請確認網路連線後再試一次。"
  read -r -p "按 Enter 鍵結束..."
  exit 1
}

# 再次解除 .pth hidden 標記
if command -v chflags >/dev/null 2>&1; then
  find .venv -name "*.pth" -exec chflags nohidden {} + 2>/dev/null || true
fi

echo ""
echo "正在啟動 qual-coder，瀏覽器將自動開啟 http://localhost:8501 ..."
echo "（要關閉工具時，直接關閉此終端機視窗或按 Ctrl+C 即可）"
echo ""

# 背景開啟瀏覽器（Streamlit 亦會自動嘗試開啟）
(sleep 3 && open "http://localhost:8501" >/dev/null 2>&1) &

PYTHONPATH="$SCRIPT_DIR/src" .venv/bin/streamlit run "$SCRIPT_DIR/app.py" --server.headless false
EXIT_CODE=$?
if [ $EXIT_CODE -ne 0 ]; then
  echo ""
  echo "程式異常結束（代碼 $EXIT_CODE）。"
  read -r -p "按 Enter 鍵結束..."
fi
