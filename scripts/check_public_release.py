"""GitHub 公開版發佈前安全與隱私檢查腳本（純唯讀檢查，絕不自動修改任何檔案）。

檢查項目：
1. git 追蹤清單（`git ls-files`）中絕不可有任何 `data/` 目錄檔案。
2. git 追蹤清單中絕不可有 `.env` 或 `.env.*`（僅允許 `.env.example`）。
3. git 追蹤清單中絕不可有 `*.mapping*` 去識別化替換對照表。
4. 檢查追蹤文字檔中是否誤留真實 Claude / Anthropic API 金鑰（`sk-ant-...`，排除 tests 內明顯的假測試字串與說明文件範例）。
5. 掃描 git 追蹤文字檔中疑似個人資料（Email、台灣手機號碼、台灣身分證字號格式，含全形正規化），
   並區分「阻斷問題」與「tests/fixtures 內刻意放置的虛構測試資料」，輸出完整報告。

用法：
    python scripts/check_public_release.py
    python scripts/check_public_release.py --repo-root /path/to/repo
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

# ── 正則規則 ─────────────────────────────────────────────────────────────────

_API_KEY_RE = re.compile(r"sk-ant-[A-Za-z0-9_\-]{10,}")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_TW_MOBILE_RE = re.compile(r"(?<!\d)09\d{2}[-\s]?\d{3}[-\s]?\d{3}(?!\d)")
_TW_NATIONAL_ID_RE = re.compile(r"(?<![A-Za-z0-9])[A-Z][12]\d{8}(?!\d)")

# 測試程式中允許的明顯假金鑰前綴／片段
_ALLOWED_TEST_KEY_MARKERS = (
    "sk-ant-mock",
    "sk-ant-test",
    "sk-ant-fake",
    "sk-ant-dummy",
    "sk-ant-example",
    "sk-ant-valid",
    "sk-ant-invalid",
    "sk-ant-secret-test",
    "sk-ant-api03-test",
    "sk-ant-xxxx",
    "sk-ant-your-key",
    "sk-ant-...",
)

# 虛構測試資料檔中刻意保留供去識別化單元測試驗證的假個資（僅限 tests/ 下）
_ALLOWED_SYNTHETIC_EMAIL_DOMAINS = (
    "@example.test",
    "@example.com",
    "@example.org",
    "@fake.test",
    "@test.local",
)
_ALLOWED_SYNTHETIC_NATIONAL_IDS = {"A123456789"}
_ALLOWED_SYNTHETIC_PHONES = {"0912345678", "0987654321", "0900000000", "0911111111"}

_BINARY_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".ico",
    ".pdf",
    ".docx",
    ".xlsx",
    ".zip",
    ".pyc",
    ".woff",
    ".woff2",
}


@dataclass
class CheckFinding:
    category: str  # forbidden_path | api_key | pii_email | pii_mobile | pii_national_id
    path: str
    line_number: int | None
    detail: str
    blocking: bool = True


@dataclass
class PublicReleaseReport:
    repo_root: Path
    tracked_file_count: int = 0
    blocking_findings: list[CheckFinding] = field(default_factory=list)
    informational_findings: list[CheckFinding] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return len(self.blocking_findings) == 0


def _list_git_tracked_files(repo_root: Path) -> list[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files"],
        capture_output=True,
        text=True,
        check=True,
    )
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _is_test_path(rel_path: str) -> bool:
    parts = Path(rel_path).parts
    return bool(parts) and parts[0] == "tests"


def _is_doc_or_example_path(rel_path: str) -> bool:
    name = Path(rel_path).name
    return name in (".env.example", "README.md", "CONTRIBUTING.md") or rel_path.startswith("docs/")


def _is_allowed_fake_key(key_str: str, rel_path: str, raw_line: str = "") -> bool:
    low = key_str.lower()
    # UI 或說明文件中的佔位符（例如 "sk-ant-api03-..."）
    if f"{key_str}..." in raw_line or f"{key_str}…" in raw_line:
        return True
    if any(low.startswith(m) for m in _ALLOWED_TEST_KEY_MARKERS):
        return True
    if _is_test_path(rel_path) and any(
        tok in low
        for tok in (
            "mock",
            "test",
            "fake",
            "dummy",
            "sample",
            "unit",
            "audit",
            "secret",
            "session",
            "dotenv",
            "broken",
            "leak",
            "debug",
            "abcdef",
            "1234",
            "0000",
            "1111",
            "2222",
            "3333",
        )
    ):
        return True
    if _is_doc_or_example_path(rel_path) and ("xxxx" in low or "example" in low or "your" in low):
        return True
    return False


def _is_allowed_synthetic_pii(category: str, matched: str, rel_path: str) -> bool:
    if not _is_test_path(rel_path):
        # 允許 README/docs 中的 @example.test / @example.com 範例信箱
        if category == "pii_email" and _is_doc_or_example_path(rel_path):
            return any(matched.lower().endswith(dom) for dom in _ALLOWED_SYNTHETIC_EMAIL_DOMAINS)
        return False

    if category == "pii_email":
        return any(matched.lower().endswith(dom) for dom in _ALLOWED_SYNTHETIC_EMAIL_DOMAINS)
    if category == "pii_national_id":
        return matched.upper() in _ALLOWED_SYNTHETIC_NATIONAL_IDS
    if category == "pii_mobile":
        digits = re.sub(r"\D+", "", matched)
        return digits in _ALLOWED_SYNTHETIC_PHONES
    return False


def check_public_release(repo_root: Path | str) -> PublicReleaseReport:
    """檢查指定 git 儲存庫的追蹤檔案是否符合公開發佈隱私與安全標準（不修改任何檔案）。"""
    root = Path(repo_root).resolve()
    tracked = _list_git_tracked_files(root)
    report = PublicReleaseReport(repo_root=root, tracked_file_count=len(tracked))

    for rel in tracked:
        p = Path(rel)
        parts = p.parts
        name = p.name

        # 1. 禁止追蹤 data/
        if parts and parts[0] == "data":
            report.blocking_findings.append(
                CheckFinding(
                    category="forbidden_path",
                    path=rel,
                    line_number=None,
                    detail="禁止將本機研究資料目錄 `data/` 內的檔案納入 git 追蹤。",
                    blocking=True,
                )
            )

        # 2. 禁止追蹤 .env（僅允許 .env.example）
        if (name == ".env" or name.startswith(".env.")) and name != ".env.example":
            report.blocking_findings.append(
                CheckFinding(
                    category="forbidden_path",
                    path=rel,
                    line_number=None,
                    detail="禁止將含金鑰或本機設定的 `.env` 檔案納入 git 追蹤。",
                    blocking=True,
                )
            )

        # 3. 禁止追蹤 *.mapping*
        if ".mapping" in name.lower():
            report.blocking_findings.append(
                CheckFinding(
                    category="forbidden_path",
                    path=rel,
                    line_number=None,
                    detail="禁止將去識別化替換對照表（`*.mapping*`）納入 git 追蹤。",
                    blocking=True,
                )
            )

        full_path = root / rel
        if not full_path.is_file():
            continue
        if full_path.suffix.lower() in _BINARY_EXTENSIONS:
            continue

        try:
            content = full_path.read_text(encoding="utf-8")
        except Exception:
            continue

        for line_no, raw_line in enumerate(content.splitlines(), start=1):
            norm_line = unicodedata.normalize("NFKC", raw_line)

            # 4. 疑似 API 金鑰檢查
            for m in _API_KEY_RE.finditer(norm_line):
                token = m.group(0)
                if _is_allowed_fake_key(token, rel, norm_line):
                    report.informational_findings.append(
                        CheckFinding(
                            category="api_key",
                            path=rel,
                            line_number=line_no,
                            detail=f"測試／文件佔位假金鑰（已排除）：{token[:14]}…",
                            blocking=False,
                        )
                    )
                else:
                    report.blocking_findings.append(
                        CheckFinding(
                            category="api_key",
                            path=rel,
                            line_number=line_no,
                            detail=f"偵測到疑似真實 Anthropic API 金鑰（{token[:10]}…）。",
                            blocking=True,
                        )
                    )

            # 5. 個資格式掃描（Email / 台灣手機 / 台灣身分證字號）
            for cat, pattern, label in (
                ("pii_email", _EMAIL_RE, "Email"),
                ("pii_mobile", _TW_MOBILE_RE, "台灣手機號碼"),
                ("pii_national_id", _TW_NATIONAL_ID_RE, "台灣身分證字號格式"),
            ):
                for m in pattern.finditer(norm_line):
                    val = m.group(0)
                    # 忽略程式碼正則定義行或本檢查腳本自身的白名單定義
                    if rel == "scripts/check_public_release.py":
                        continue
                    if _is_allowed_synthetic_pii(cat, val, rel):
                        report.informational_findings.append(
                            CheckFinding(
                                category=cat,
                                path=rel,
                                line_number=line_no,
                                detail=f"虛構測試資料（{label}）：{val}",
                                blocking=False,
                            )
                        )
                    else:
                        report.blocking_findings.append(
                            CheckFinding(
                                category=cat,
                                path=rel,
                                line_number=line_no,
                                detail=f"偵測到疑似{label}：{val}",
                                blocking=True,
                            )
                        )

    return report


def format_report(report: PublicReleaseReport) -> str:
    lines: list[str] = [
        "=== qual-coder GitHub 公開版發佈檢查報告 ===",
        f"檢查目錄：{report.repo_root}",
        f"已掃描 git 追蹤檔案數：{report.tracked_file_count}",
        f"阻斷問題數：{len(report.blocking_findings)}",
        f"資訊提醒數（虛構測試資料／測試假金鑰）：{len(report.informational_findings)}",
        "",
    ]

    if report.blocking_findings:
        lines.append("【❌ 未通過：發現以下必須處理的問題】")
        for f in report.blocking_findings:
            loc = f"{f.path}:{f.line_number}" if f.line_number else f.path
            lines.append(f"  - [{f.category}] {loc} -> {f.detail}")
        lines.append("")
    else:
        lines.append("【✅ 通過：未發現外洩的 data/、.env、對照表、API 金鑰或非測試用個資】")
        lines.append("")

    if report.informational_findings:
        lines.append("【ℹ 已檢視的虛構測試資料與測試佔位字串（不阻斷）】")
        for f in report.informational_findings:
            loc = f"{f.path}:{f.line_number}" if f.line_number else f.path
            lines.append(f"  - [{f.category}] {loc} -> {f.detail}")
        lines.append("")

    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="qual-coder 公開版安全與個資檢查工具（唯讀）")
    parser.add_argument(
        "--repo-root",
        default=str(Path(__file__).resolve().parents[1]),
        help="Git 儲存庫根目錄（預設為專案根目錄）",
    )
    args = parser.parse_args(argv)
    report = check_public_release(args.repo_root)
    print(format_report(report))
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
