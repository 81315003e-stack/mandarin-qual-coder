"""本機路徑與專案設定（支援 QUALCODER_BASE_DIR 覆寫根目錄）。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ProjectPaths:
    """管理本機資料目錄，將敏感對照表、一般處理結果、自訂卡片與專案狀態分開存放。"""

    base_dir: Path

    @property
    def data_dir(self) -> Path:
        return self.base_dir / "data"

    @property
    def private_dir(self) -> Path:
        """存放去識別化替換對照表（已於 .gitignore 排除）。"""
        return self.data_dir / "private"

    @property
    def processed_dir(self) -> Path:
        """存放確認後的去識別化文本與關卡快照。"""
        return self.data_dir / "processed"

    @property
    def logs_dir(self) -> Path:
        """存放決策紀錄（JSONL）。"""
        return self.data_dir / "logs"

    @property
    def cards_dir(self) -> Path:
        """存放使用者自訂方法論卡與框架卡（已於 .gitignore 排除）。"""
        return self.data_dir / "cards"

    @property
    def custom_methods_dir(self) -> Path:
        """存放使用者自訂方法論卡 YAML。"""
        return self.cards_dir / "methods"

    @property
    def custom_frameworks_dir(self) -> Path:
        """存放使用者自訂理論框架卡 YAML。"""
        return self.cards_dir / "frameworks"

    @property
    def decision_log_path(self) -> Path:
        return self.logs_dir / "decisions.jsonl"

    @property
    def llm_usage_log_path(self) -> Path:
        """存放 Claude API 用量紀錄（JSONL，絕不含金鑰與文本內容）。"""
        return self.logs_dir / "llm_usage.jsonl"

    @property
    def dotenv_path(self) -> Path:
        """專案根目錄下的 .env 檔案路徑。"""
        return self.base_dir / ".env"

    @property
    def project_state_path(self) -> Path:
        """存放跨關卡共用的專案狀態 JSON（供 M3 及後續關卡讀取）。"""
        return self.data_dir / "project_state.json"

    @property
    def codebook_dir(self) -> Path:
        """存放各專案編碼簿與人工標記（`data/codebook/<專案>/`）。"""
        return self.data_dir / "codebook"

    @property
    def semantic_dir(self) -> Path:
        """存放 ④ 語意擴增執行紀錄（`data/semantic/<專案>/runs/<run_id>.json`）。"""
        return self.data_dir / "semantic"

    @property
    def analysis_dir(self) -> Path:
        """存放 ⑤ 分析結果釘選引文、分析備忘錄與設定（`data/analysis/<專案>/`）。"""
        return self.data_dir / "analysis"

    @property
    def cases_dir(self) -> Path:
        """存放各專案案例分組與屬性定義／屬性值（`data/cases/<專案>/attributes.yaml`）。"""
        return self.data_dir / "cases"

    @property
    def journal_dir(self) -> Path:
        """存放各專案研究日誌（反思日誌，`data/journal/<專案>/entries.jsonl`）。"""
        return self.data_dir / "journal"

    @property
    def llm_debug_dir(self) -> Path:
        """存放 ④ 除錯模式開啟時的 API 請求／回應紀錄（`data/logs/llm_debug/<run_id>/`，勿外流）。"""
        return self.logs_dir / "llm_debug"

    def ensure_dirs(self) -> None:
        self.private_dir.mkdir(parents=True, exist_ok=True)
        self.processed_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.custom_methods_dir.mkdir(parents=True, exist_ok=True)
        self.custom_frameworks_dir.mkdir(parents=True, exist_ok=True)
        self.codebook_dir.mkdir(parents=True, exist_ok=True)
        self.semantic_dir.mkdir(parents=True, exist_ok=True)
        self.analysis_dir.mkdir(parents=True, exist_ok=True)
        self.cases_dir.mkdir(parents=True, exist_ok=True)
        self.journal_dir.mkdir(parents=True, exist_ok=True)


def get_default_paths(base_dir: Path | str | None = None) -> ProjectPaths:
    if base_dir is not None:
        root = Path(base_dir).resolve()
    else:
        env_dir = os.environ.get("QUALCODER_BASE_DIR")
        root = Path(env_dir).resolve() if env_dir else Path.cwd().resolve()
    return ProjectPaths(base_dir=root)
