# qual-coder｜質性文本分析工具（Traditional Chinese Qualitative Text Analysis Tool）

> **理論中立・人主導・可追溯**的開源質性文本分析工具，專為不熟悉寫程式的人文社會科學研究者與研究生設計。  
> **[English documentation follows below / 英文說明請見下半部](#english-documentation)**

---

## 這是什麼？

`qual-coder` 是一套以繁體中文（台灣用語）為主、於本機執行的質性文本分析工具（Python 3.12 + Streamlit），支援**訪談逐字稿**（`.docx`、`.txt`、`.srt`、`.pdf`）與**社群貼文／留言**（`.csv`、`.json`）。

它陪你走完從**本機去識別化 → 選定方法論與理論框架 → 建立與修訂編碼簿 → 語意擴增（選用）→ 統計圖表、分析備忘錄與論文審計軌跡**的完整質性研究流程。

> **沒有 API 金鑰也能完整走完 ①→②→③→⑤，並使用案例屬性比較與研究日誌！**  
> 去識別化、方法論推薦、引導試編、規則積木、人工標記、編碼者一致性、案例與屬性管理、頻率／案例矩陣／共現／依屬性比較／方法論檢視、手寫備忘錄、研究日誌、審計軌跡與專案備份全數在本機離線運作；只有需要 AI 提問、④ 語意擴增或 ⑤ AI 備忘錄起草時，才需要填入你自己的 Claude API 金鑰。

---

## 核心設計原則

1. **人主導、AI 僅輔助**：所有代碼命名、規則修改、候選接受／拒絕與分析詮釋皆由研究者決定；AI 不可發明代碼名稱，也不可取代研究者下結論。
2. **理論中立、兩層分離**：將「方法論卡（分析流程）」與「理論框架卡（分析概念）」分離，內建主題分析（Braun & Clarke）、質性內容分析（Mayring）、建構主義紮根理論（Charmaz）與布迪厄實踐理論、自我調節學習等卡片，皆可自由替換或自訂。
3. **AI 只提問、只提候選**：新手引導模式下「給我提示」只問反思問題、不給代碼名稱；語意擴增只提候選段落並附逐字引文程式驗證，須逐筆人工接受才進入最終編碼。
4. **不從框架自動產生關鍵詞**：演繹起點只從理論框架卡帶入「概念名稱與定義」，系統絕不自動幫你決定比對關鍵詞，概念操作化永遠掌握在研究者手中。
5. **全程可追溯與研究者反思**：每個最終編碼皆保留來源（`rule` / `manual` / `llm_accepted`），所有關鍵決策自動寫入 JSONL 決策紀錄，搭配跨階段**研究日誌（反思日誌）**可針對重大決策一鍵寫反思，最終一鍵產出審計軌跡與中／英文論文「AI 使用聲明」草稿。
6. **案例屬性比較與私人筆記隔離**：支援將多份文件歸併為同一案例並加上分析屬性，在 ⑤ 做純描述性的「代碼 × 屬性類別」比較（`n < 3` 自動標示小樣本提醒、不做統計檢定）；屬性與日誌預設絕不送給 AI，且在備忘錄、日誌與代碼卡欄位中，**`#####`（或全形 `＃＃＃＃＃`）之後的內容皆為私人筆記**，永遠不會送給 AI 或出現在審計報告中。

---

## 五個關卡流程圖

```text
┌──────────────────────┐     ┌──────────────────────┐     ┌───────────────────────────────┐
│ ① 匯入與去識別化     │ ──▶ │ ② 選定方法與理論     │ ──▶ │ ③ 建立編碼表（引導／專家模式）│
│ 純本機規則＋人工確認 │確認 │ 問卷規則推薦／自訂卡 │確認 │ 試編・規則積木・決策點・一致性│
│ 對照表僅留本機private│     │ 寫入決策紀錄與快照   │     │ 匯出 Excel/YAML/MD/REFI-QDA   │
└──────────────────────┘     └──────────────────────┘     └──────────────┬────────────────┘
                                                                         │ 匯出／確認編碼簿
                                                                         ▼
┌──────────────────────────────────────────┐     ┌────────────────────────────────────────┐
│ ⑤ 分析結果、備忘錄與審計軌跡             │ ◀── │ ④ 語意擴增（選用・Haiku 5.5）          │
│ 頻率・案例×代碼・共現・方法論專屬檢視    │確認 │ 依研究者定義找漏網候選＋引文程式驗證   │
│ Sonnet 備忘錄草稿（可手寫）・審計報告    │回寫 │ 逐筆人工接受（llm_accepted）／回寫規則 │
└──────────────────────────────────────────┘     └────────────────────────────────────────┘
```

---

## 安裝與啟動（給不會寫程式的人，一步一步來）

### 方式一：一鍵啟動腳本（推薦新手）

#### macOS 使用者
1. 先確認電腦已安裝 **Python 3.12**：若尚未安裝，請前往 [python.org/downloads/macos/](https://www.python.org/downloads/macos/) 下載並安裝 Python 3.12。
2. 下載或解壓縮本專案資料夾到你的電腦（例如「文件」資料夾中）。
3. 在專案資料夾中找到 **`start_mac.command`**，直接**雙擊執行**。
   - 若 macOS 顯示「無法打開，因為無法驗證開發者」：請對 `start_mac.command` 按**右鍵 → 打開**，再點「打開」即可。
   - 腳本會自動檢查 Python 3.12、建立 `.venv` 虛擬環境、處理 macOS `.pth` 隱藏屬性問題、安裝必要套件並自動開啟瀏覽器（`http://localhost:8501`）。

#### Windows 使用者
1. 先確認電腦已安裝 **Python 3.12**：前往 [python.org/downloads/windows/](https://www.python.org/downloads/windows/) 下載安裝，**安裝畫面最下方務必勾選「Add python.exe to PATH」**。
2. 下載或解壓縮本專案資料夾到你的電腦。
3. 直接雙擊資料夾中的 **`start_windows.bat`**。
   - 腳本會自動建立 `.venv`、安裝套件並開啟瀏覽器畫面。
   - 疑難排解：若雙擊沒反應或視窗一閃即逝，請在資料夾空白處按右鍵「在終端機中開啟」，輸入 `.\start_windows.bat` 後按 Enter 執行（開頭的 `.\` 不能省略），並截圖訊息。

### 方式二：使用終端機安裝（進階使用者）

```bash
# 1. 建立並啟用 Python 3.12 虛擬環境
python3.12 -m venv .venv
source .venv/bin/activate          # Windows PowerShell: .venv\Scripts\Activate.ps1

# 2. 安裝專案與測試工具
pip install -e ".[dev]"

# 3. 啟動介面
streamlit run app.py
```

---

## 快速體驗（不用 API 金鑰，5 分鐘用假資料跑完 ① → ⑤）

本專案 `tests/fixtures/` 內建完全虛構的範例逐字稿（`sample_interview.txt` 與 `sample_interview_p02.txt`）與社群資料（`sample_social.csv`），你可以完全離線完整體驗：

1. **① 匯入與去識別化**：依序上傳 `tests/fixtures/sample_interview.txt` 與 `tests/fixtures/sample_interview_p02.txt` → 按「執行本機偵測」→ 按「全部設為接受」→ 按「確認去識別化並儲存至本機」。
2. **② 選定方法與理論**：在引導或專家模式選擇一張方法論卡（例如「質性內容分析（Mayring）」或「主題分析（Braun & Clarke）」），選搭「布迪厄實踐理論」，填入一句理由並確認。
3. **③ 建立編碼表**：
   - 勾選剛去識別化的 2 份文件；若選了布迪厄框架，可先一鍵帶入「慣習」、「文化資本」、「社會資本」等概念（只帶入名稱與定義）。
   - 為「慣習」加入規則積木（例如納入詞：`理所當然`、`沒想過`），或直接手動標記幾段文字並儲存。
4. **跳過 ④（不需 API 金鑰）直接進入 ⑤ 分析結果與報告**：
   - 檢視 **📊 頻率統計**、**🧩 案例 × 代碼與共現矩陣**、**💬 代表性引文（試著釘選一段）**、**🧭 方法論專屬檢視**。
   - 到 **📝 分析備忘錄** 建立一份「研究者完全手寫」備忘錄並匯出 `.docx`。
   - 到 **📋 審計軌跡與備份** 下載完整審計軌跡報告（含離線版中英文 AI 使用聲明）與專案備份 `.zip`。

---

## 如何設定 Claude API 金鑰（直接於介面貼上，不用改設定檔）

只有使用 **③「給我提示」**、**④ 語意擴增** 與 **⑤ AI 備忘錄草稿** 時才需要 API 金鑰：

1. 前往 [Anthropic Console](https://console.anthropic.com/) 登入，在 **Billing** 儲值少量金額（例如 5 美元），再到 **API Keys → Create Key** 複製以 `sk-ant-` 開頭的金鑰。
2. 啟動 `qual-coder` 後，點選左側邊欄 **「⚙ AI 設定（Claude API）」**。
3. 貼上金鑰（會以密碼圓點遮罩），選擇儲存位置：
   - **只在這次使用**：僅暫存於本次瀏覽記憶體，關掉瀏覽器即清除（適合公用電腦）。
   - **記在這台電腦**：自動寫入專案根目錄 `.env`（檔案權限 `600`，且 `.gitignore` 已排除，絕不上傳 GitHub）。
4. 按 **「測試並儲存」**（使用免費 `count_tokens` 驗證，通過才會存檔），並可設定**每月預算上限（USD）**與**預算週期起始日**（達 80% 警告、達 100% 自動停止呼叫）。

---

## 費用說明

> **提醒：API 價格可能隨時變動，實際費率請一律以 [Anthropic 官方定價頁面](https://www.anthropic.com/pricing) 為準。**

- 本工具採「使用者自備 API 金鑰（BYOK）」模式，工具本身完全免費開源；只有呼叫 Claude API 時才會由你的 Anthropic 帳戶按量計費。
- 預設模型分工：
  - **Claude Haiku 5.5**（`claude-haiku-5-5`）：用於 ④ 語意擴增大量段落比對，費用低廉，且支援免費 `count_tokens` 執行前費用估算與試跑 5 段。
  - **Claude Sonnet 5.5**（`claude-sonnet-5-5`）：用於 ③ 引導提問與 ⑤ 分析備忘錄草稿。
- 所有呼叫都會啟用 prompt caching 以節省重複成本，並可在「⚙ AI 設定」與「⑤ 審計軌跡」隨時查看累計 tokens 與估算費用。

---

## 隱私與研究倫理

- **強制先去識別化**：送往 Claude API 的文本必須來自 `data/processed/` 內經 ① 人工確認的去識別化檔案（程式強制驗證 `verify_deidentified_document`）。
- **替換對照表永不外傳**：`data/private/*.mapping.json` 只留在本機，已由 `.gitignore` 排除，專案備份 `.zip` 預設亦不包含（若研究者主動勾選包含，須二次確認並顯示高機密警示）。
- **首次倫理同意確認**：首次呼叫外部 AI 前，系統會要求研究者確認資料已去識別化且符合研究知情同意書規範，並記入決策紀錄。
- **案例屬性、研究日誌與私人筆記保護**：案例屬性（`data/cases/`）與研究日誌（`data/journal/`）預設皆不送給 AI（備忘錄起草時若需附帶屬性，須主動勾選並先檢視送出欄位預覽）；凡寫於 `#####`（或全形 `＃＃＃＃＃`）之後的私人筆記，永遠不會進入任何 AI 請求、除錯紀錄或審計報告，匯出備忘錄與日誌時亦預設排除。
- **資料絕不上傳到 GitHub**：`data/`、`.env`、`*.mapping*` 皆已排除於 `.gitignore`。發佈或提交前可執行 `python scripts/check_public_release.py` 掃描追蹤檔案，避免誤傳真實資料或個資。

---

## 貢獻卡片庫

我們非常歡迎質性研究者透過 Pull Request 貢獻新的**方法論卡**（如 IPA、框架分析、敘事分析）或**理論框架卡**（如 TAM/UTAUT、資訊行為模式、活動理論）。  
請參考 [`CONTRIBUTING.md`](CONTRIBUTING.md) 與範本檔 [`docs/card_template_method.yaml`](docs/card_template_method.yaml)、[`docs/card_template_framework.yaml`](docs/card_template_framework.yaml)。

---

## 引用方式（Citation）

如果您在學位論文或期刊文章中使用了 `qual-coder`，建議同時附上「⑤ 審計軌跡」自動產生的 AI 使用聲明，並參考以下格式引用本工具：

```text
qual-coder contributors. (2026). qual-coder: A human-led, theory-neutral qualitative text analysis tool for Traditional Chinese (Version 0.1.0) [Computer software]. https://github.com/81315003e-stack/mandarin-qual-coder
```

---

## 授權條款

本專案採用 [MIT License](LICENSE) 開源授權。

---
---

# English Documentation

## What is qual-coder?

**qual-coder** is an open-source, local-first, Traditional Chinese–oriented qualitative text analysis workbench built with Python 3.12 and Streamlit. Designed specifically for humanities and social science researchers without programming backgrounds, it supports interview transcripts (`.docx`, `.txt`, `.srt`, `.pdf`) and social media posts/comments (`.csv`, `.json`).

It guides researchers through five auditable stages:
1. **① Import & Local De-identification** (100% offline rule detection + custom lists + item-by-item human confirmation; mapping tables stored locally in `data/private/`).
2. **② Method & Theory Selection** (Two-layer YAML card library separating *Method Cards* from *Framework Cards*; transparent rule-based recommender; custom/cloned cards with quality gates).
3. **③ Codebook Construction** (Guided 6-step wizard & Expert mode; no-regex rule builder with Traditional/Simplified normalization; manual annotations; automated decision points; intra-/inter-coder agreement; Excel, YAML, Markdown, and REFI-QDA `.qdc` export).
4. **④ Semantic Expansion (Optional, Claude Haiku 5.5)** (Finds rule-missed candidate segments strictly from the researcher's own codebook definitions; programmatic verbatim quote verification; human-in-the-loop accept/reject tracking `llm_accepted`; pre-run `count_tokens` cost estimation & 5-segment pilot).
5. **⑤ Analysis, Memos & Audit Trail** (100% local frequencies with hierarchy rollup, case-by-code & co-occurrence matrices with Jaccard index, descriptive **cross-attribute coding comparisons** with numeric binning and small-sample `n < 3` warnings without statistical significance tests, pinned representative quotes, methodology-specific views for Braun & Clarke TA / Mayring QCA / Charmaz GT, Sonnet 5.5 analytical memo drafting with programmatic citation verification or fully manual memos, Markdown/Word/Excel audit trail reports with ready-to-paste bilingual AI Use Disclosure statements, and one-click project `.zip` backup/restore).
6. **Cross-Stage Research Tools (`👥 Cases & Attributes` & `📓 Research Journal`)**: Group multiple transcripts into a single case, define categorical/numeric/text attributes via table editor or validated Excel/CSV templates, and keep a chronological reflexive research journal with tag/stage/date filters and one-click reflection links from key decision-log events. Both cases/attributes and journal entries are stored locally, included in `.zip` project backups, and **never sent to AI by default** (case attributes can only be opted in per-column with a pre-send preview during memo drafting; no AI feature reads the journal).

## Core Design Principles

- **Human-led, AI-assisted**: Researchers own all code names, rule edits, coding acceptances, and interpretations.
- **Theory-neutral**: Methodologies and theoretical frameworks are modular, swappable YAML cards rather than hard-coded workflows.
- **Bounded AI roles**: Guided coding hints only ask reflective questions (never suggest code names); semantic expansion only proposes verifiable candidates; analytical memos require programmatically verified segment citations and researcher revision/finalization.
- **No auto-generated keywords from theoretical frameworks**: Deductive imports copy only construct names and definitions; operationalization stays strictly with the researcher.
- **Private notes boundary (`#####`)**: Anything written after `#####` (or fullwidth `＃＃＃＃＃`) in memos, journal entries, or codebook fields is strictly private—stripped before any AI prompt, debug log, usage log, default export, or audit report.
- **Full traceability**: Every coding records its provenance (`rule`, `manual`, `llm_accepted`), and every decision is appended to a JSONL audit log.

## Installation & Quick Start

### One-click Launchers (No Terminal Needed)
- **macOS**: Install Python 3.12 from [python.org](https://www.python.org/downloads/macos/), then double-click `start_mac.command` (right-click → Open on first run).
- **Windows**: Install Python 3.12 from [python.org](https://www.python.org/downloads/windows/) (check **"Add python.exe to PATH"**), then double-click `start_windows.bat`.
  - Troubleshooting: If double-clicking does nothing or the window closes immediately, right-click an empty area in the folder, select **"Open in Terminal"**, type `.\start_windows.bat` (including the leading `.\`) and press Enter, then take a screenshot of the output.

### Command-line Installation
```bash
python3.12 -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\Activate.ps1
pip install -e ".[dev]"
streamlit run app.py
```

### Offline Quickstart (No API Key Required)
Use the synthetic fixture transcripts in `tests/fixtures/sample_interview.txt` and `tests/fixtures/sample_interview_p02.txt` to walk through Stages ① → ② → ③ → ⑤ completely offline without configuring an API key.

## Configuring Your Claude API Key & Costs

- Open **「⚙ AI 設定（Claude API）」** in the sidebar and paste your Anthropic API key (`sk-ant-...`) — choose session-only memory or local `.env` (permissions `0600`, excluded via `.gitignore`).
- Set monthly spending caps and billing cycle reset days directly in the UI (warns at 80%, halts calls at 100%).
- **Pricing disclaimer**: Model pricing is subject to change; please verify current rates on the [Anthropic Pricing page](https://www.anthropic.com/pricing).

## Privacy, Ethics & Public Release Checks

- Only human-confirmed de-identified documents from `data/processed/` can ever be sent to the API.
- `data/`, `.env`, and `*.mapping*` are excluded by `.gitignore`. Run `python scripts/check_public_release.py` before committing or publishing to verify no private data, secrets, or unredacted PII are tracked by Git.

## Contributing Cards & License

See [`CONTRIBUTING.md`](CONTRIBUTING.md) and the YAML templates in [`docs/`](docs/) to contribute new Method Cards or Framework Cards.

Released under the [MIT License](LICENSE).
