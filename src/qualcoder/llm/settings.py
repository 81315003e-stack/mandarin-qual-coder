"""Claude API 金鑰與月預算設定管理（環境變數 → 本機 .env → 本次工作階段）。

安全設計：
- 金鑰優先序：(1) 環境變數 ANTHROPIC_API_KEY → (2) 專案根目錄 .env → (3) Streamlit session_state（僅記憶體）。
- 寫入 .env 時保留檔案內所有其他設定與註解，並將檔案權限設為 0o600（僅本機使用者可讀寫）。
- 提供遮罩（mask_key）與敏感字串清理（sanitize_secret），確保金鑰絕不外洩至介面、紀錄或例外訊息。
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Literal, MutableMapping

from dotenv import dotenv_values

from qualcoder.config import get_default_paths

ENV_API_KEY_NAME = "ANTHROPIC_API_KEY"
ENV_MONTHLY_BUDGET_NAME = "MONTHLY_BUDGET_USD"
ENV_BUDGET_RESET_DAY_NAME = "BUDGET_RESET_DAY"

DEFAULT_MONTHLY_BUDGET_USD = 20.0
DEFAULT_BUDGET_RESET_DAY = 15

SESSION_API_KEY_FIELD = "_qualcoder_session_api_key"

KeySourceType = Literal["env", "dotenv", "session"]

_ASSIGN_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")
_ANTHROPIC_KEY_PATTERN = re.compile(r"sk-ant-[A-Za-z0-9_\-]{6,}")


def get_dotenv_path(base_dir: Path | str | None = None) -> Path:
    """回傳專案根目錄下的 .env 檔案路徑（支援 QUALCODER_BASE_DIR）。"""
    return get_default_paths(base_dir).dotenv_path


def _resolve_session_state(
    session_state: MutableMapping[str, Any] | None = None,
) -> MutableMapping[str, Any] | None:
    if session_state is not None:
        return session_state
    try:
        import streamlit as st
        from streamlit.runtime.scriptrunner import get_script_run_ctx

        if get_script_run_ctx() is not None:
            return st.session_state
    except Exception:
        return None
    return None


def _read_dotenv_values(base_dir: Path | str | None = None) -> dict[str, str]:
    env_path = get_dotenv_path(base_dir)
    if not env_path.exists():
        return {}
    raw = dotenv_values(env_path)
    return {k: (v or "").strip() for k, v in raw.items() if k}


def key_source(
    *,
    base_dir: Path | str | None = None,
    session_state: MutableMapping[str, Any] | None = None,
) -> KeySourceType | None:
    """回傳目前有效 API 金鑰的來源：'env' / 'dotenv' / 'session' / None。"""
    env_val = os.environ.get(ENV_API_KEY_NAME, "").strip()
    if env_val:
        return "env"

    dotenv_map = _read_dotenv_values(base_dir)
    if dotenv_map.get(ENV_API_KEY_NAME, "").strip():
        return "dotenv"

    state = _resolve_session_state(session_state)
    if state is not None:
        sess_val = str(state.get(SESSION_API_KEY_FIELD, "") or "").strip()
        if sess_val:
            return "session"

    return None


def get_api_key(
    *,
    base_dir: Path | str | None = None,
    session_state: MutableMapping[str, Any] | None = None,
) -> str | None:
    """依優先序取得目前有效的 Claude API 金鑰（env → .env → session_state）。"""
    env_val = os.environ.get(ENV_API_KEY_NAME, "").strip()
    if env_val:
        return env_val

    dotenv_map = _read_dotenv_values(base_dir)
    dotenv_val = dotenv_map.get(ENV_API_KEY_NAME, "").strip()
    if dotenv_val:
        return dotenv_val

    state = _resolve_session_state(session_state)
    if state is not None:
        sess_val = str(state.get(SESSION_API_KEY_FIELD, "") or "").strip()
        if sess_val:
            return sess_val

    return None


def set_session_api_key(
    key: str,
    *,
    session_state: MutableMapping[str, Any] | None = None,
) -> None:
    """僅將 API 金鑰存於本次工作階段記憶體中（不寫入硬碟）。"""
    cleaned = key.strip()
    if not cleaned:
        raise ValueError("API 金鑰不可為空白。")
    state = _resolve_session_state(session_state)
    if state is None:
        raise RuntimeError("目前不在工作階段環境中，無法寫入工作階段金鑰。")
    state[SESSION_API_KEY_FIELD] = cleaned


def clear_session_api_key(
    *,
    session_state: MutableMapping[str, Any] | None = None,
) -> None:
    """清除本次工作階段記憶體中的 API 金鑰。"""
    state = _resolve_session_state(session_state)
    if state is not None:
        state.pop(SESSION_API_KEY_FIELD, None)


def mask_key(key: str | None) -> str:
    """遮罩 API 金鑰：只顯示前 7 碼與後 4 碼（例如 sk-ant-…a1b2）。"""
    if not key:
        return ""
    cleaned = key.strip()
    if not cleaned:
        return ""
    if len(cleaned) <= 11:
        if len(cleaned) <= 4:
            return "***"
        return f"{cleaned[:3]}…{cleaned[-2:]}"
    return f"{cleaned[:7]}…{cleaned[-4:]}"


def sanitize_secret(text: str, secret: str | None = None) -> str:
    """移除字串中任何可能出現的 API 金鑰，避免出現在錯誤訊息、紀錄或匯出檔。"""
    cleaned = text
    if secret and secret.strip():
        cleaned = cleaned.replace(secret.strip(), "[REDACTED_KEY]")
    cleaned = _ANTHROPIC_KEY_PATTERN.sub("[REDACTED_KEY]", cleaned)
    return cleaned


def _format_env_value(value: str) -> str:
    """安全序列化 .env 值（若有空白或特殊符號則加雙引號，禁止換行）。"""
    single_line = value.replace("\r", "").replace("\n", "").strip()
    if any(ch in single_line for ch in (" ", "\t", "#", '"', "'")):
        escaped = single_line.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return single_line


def _upsert_dotenv_var(
    var_name: str,
    value: str,
    *,
    base_dir: Path | str | None = None,
) -> Path:
    """在 .env 中更新或新增指定變數，完整保留檔案中所有其他行與註解，權限設為 0o600。"""
    env_path = get_dotenv_path(base_dir)
    env_path.parent.mkdir(parents=True, exist_ok=True)

    formatted_line = f"{var_name}={_format_env_value(value)}"
    existing_lines: list[str] = []
    if env_path.exists():
        existing_lines = env_path.read_text(encoding="utf-8").splitlines()

    new_lines: list[str] = []
    replaced = False
    for line in existing_lines:
        match = _ASSIGN_LINE_RE.match(line)
        if match and match.group(1) == var_name:
            if not replaced:
                new_lines.append(formatted_line)
                replaced = True
            # 若原本有重複同名行，其餘一併移除
            continue
        new_lines.append(line)

    if not replaced:
        new_lines.append(formatted_line)

    content = "\n".join(new_lines).rstrip("\n") + "\n"
    env_path.write_text(content, encoding="utf-8")
    os.chmod(env_path, 0o600)
    return env_path


def _remove_dotenv_var(
    var_name: str,
    *,
    base_dir: Path | str | None = None,
) -> bool:
    """從 .env 中移除指定變數，完整保留其他行；回傳是否有實際移除。"""
    env_path = get_dotenv_path(base_dir)
    if not env_path.exists():
        return False

    existing_lines = env_path.read_text(encoding="utf-8").splitlines()
    new_lines: list[str] = []
    removed = False
    for line in existing_lines:
        match = _ASSIGN_LINE_RE.match(line)
        if match and match.group(1) == var_name:
            removed = True
            continue
        new_lines.append(line)

    if not removed:
        return False

    content = ("\n".join(new_lines).rstrip("\n") + "\n") if new_lines else ""
    env_path.write_text(content, encoding="utf-8")
    os.chmod(env_path, 0o600)
    return True


def save_key_to_dotenv(key: str, *, base_dir: Path | str | None = None) -> Path:
    """將 ANTHROPIC_API_KEY 寫入專案根目錄 .env（保留其他行），並設定檔案權限 0o600。"""
    cleaned = key.strip()
    if not cleaned:
        raise ValueError("API 金鑰不可為空白。")
    return _upsert_dotenv_var(ENV_API_KEY_NAME, cleaned, base_dir=base_dir)


def remove_key_from_dotenv(*, base_dir: Path | str | None = None) -> bool:
    """從專案根目錄 .env 移除 ANTHROPIC_API_KEY（保留其他行）。"""
    return _remove_dotenv_var(ENV_API_KEY_NAME, base_dir=base_dir)


def get_monthly_budget_usd(*, base_dir: Path | str | None = None) -> float:
    """取得每月預算上限（美元）：環境變數 → .env → 預設 20.0。"""
    raw = os.environ.get(ENV_MONTHLY_BUDGET_NAME, "").strip()
    if not raw:
        raw = _read_dotenv_values(base_dir).get(ENV_MONTHLY_BUDGET_NAME, "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_MONTHLY_BUDGET_USD


def save_monthly_budget_usd(budget_usd: float, *, base_dir: Path | str | None = None) -> Path:
    """將 MONTHLY_BUDGET_USD 寫入專案根目錄 .env（保留其他行，權限 0o600）。"""
    if budget_usd <= 0:
        raise ValueError("每月預算上限必須大於 0。")
    formatted = f"{budget_usd:.2f}".rstrip("0").rstrip(".")
    return _upsert_dotenv_var(ENV_MONTHLY_BUDGET_NAME, formatted, base_dir=base_dir)


def get_budget_reset_day(*, base_dir: Path | str | None = None) -> int:
    """取得預算週期起始日（每月幾號重置，1–28，預設每月 15 日）。"""
    raw = os.environ.get(ENV_BUDGET_RESET_DAY_NAME, "").strip()
    if not raw:
        raw = _read_dotenv_values(base_dir).get(ENV_BUDGET_RESET_DAY_NAME, "").strip()
    if raw:
        try:
            day = int(raw)
            if 1 <= day <= 28:
                return day
        except ValueError:
            pass
    return DEFAULT_BUDGET_RESET_DAY


def save_budget_reset_day(day: int, *, base_dir: Path | str | None = None) -> Path:
    """將 BUDGET_RESET_DAY（1–28）寫入專案根目錄 .env（保留其他行，權限 0o600）。"""
    if not (1 <= int(day) <= 28):
        raise ValueError("預算週期起始日必須介於每月 1 日至 28 日之間。")
    return _upsert_dotenv_var(ENV_BUDGET_RESET_DAY_NAME, str(int(day)), base_dir=base_dir)
