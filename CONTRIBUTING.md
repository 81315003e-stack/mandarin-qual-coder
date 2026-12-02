# 貢獻卡片庫指南（Contributing to qual-coder）

感謝您願意一起建立開放、理論中立的中文質性研究方法論與理論框架知識庫！  
即使您不會寫程式，也完全可以透過提交一張 YAML 卡片來貢獻您熟悉的質性方法論或學科理論。

---

## 一、卡片庫的兩層結構

在 `qual-coder` 中，知識庫嚴格區分為兩層：

| 類型 | 存放目錄 | 範本檔案 | 用途 |
|---|---|---|---|
| **方法論卡（Method Card）** | `src/qualcoder/cards/builtin/methods/` | [`docs/card_template_method.yaml`](docs/card_template_method.yaml) | 規範分析流程、分析單位、階段與 AI 角色邊界、備忘錄提問與品質判準 |
| **理論框架卡（Framework Card）** | `src/qualcoder/cards/builtin/frameworks/` | [`docs/card_template_framework.yaml`](docs/card_template_framework.yaml) | 提供演繹或混合編碼的概念名稱、定義與概念間關係（系統只帶入概念名稱與定義，不自動產生比對關鍵詞） |

---

## 二、品質門檻（必須符合才能合併 PR）

每一張提交的卡片都必須通過系統的 Pydantic Schema 與品質門檻檢查（`evaluate_card_quality`）：

1. **必須有文獻出處（`references`）**：至少包含 1 筆清楚、可查證的原始方法論或理論書目（建議 APA 格式）。
2. **每個概念都必須有定義（框架卡）**：`constructs` 不可為空，且每一個概念都必須有非空白的 `id`、`name` 與 `definition`。
3. **方法論卡須清楚界定 `ai_role`**：每一個 `stages` 階段都必須填寫 `ai_role`，說明該階段 AI 可以輔助什麼、絕不可取代研究者做什麼。
4. **檔案命名與 ID 一致**：`id` 只能使用英數字、底線（`_`）與連字號（`-`），且檔名為 `<id>.yaml`。
5. **語言**：請使用流暢的**繁體中文（台灣學術用語）**，必要時可在括號內附英文原文術語。

---

## 三、著作權與研究倫理規範（非常重要）

- **只寫您自己整理的摘要**：請以自己的話撰寫定義、階段說明、誤區與備忘錄提問，並附上原始文獻書目。**絕對不可直接複製貼上受著作權保護的書籍、教科書或期刊論文大段原文。**
- **不可包含真實受訪者資料**：若您在 PR 中附帶範例或測試，內容必須為 100% 虛構資料，不可含真實姓名、信箱、手機、身分證字號或任何未去識別化語料。
- **不要放入 `data/`、`.env` 或 `*.mapping*`**：提交前請執行本機公開檢查腳本確認乾淨。

---

## 四、`review_status` 審查流程

所有卡片皆有 `review_status` 欄位，用來向使用者誠實標示審查狀態：

1. **新提交卡片**：請一律設為 `review_status: draft-needs-expert-review`。
2. **Pull Request 審查**：
   - 自動化 CI 會執行 `pytest`（包含卡片 Schema 與品質門檻測試）與 `scripts/check_public_release.py`（隱私與公開版檢查）。
   - 維護者或熟悉該方法論／理論的領域審閱者會檢視定義準確性、AI 角色邊界與文獻出處。
3. **審查通過後**：由維護者或領域專家將欄位更新為 `review_status: reviewed`（可於 PR 討論區留下審閱註記）。

---

## 五、如何提交 Pull Request

1. Fork 本儲存庫並建立新分支（例如 `feat/card-ipa-smith`）。
2. 複製 [`docs/card_template_method.yaml`](docs/card_template_method.yaml) 或 [`docs/card_template_framework.yaml`](docs/card_template_framework.yaml) 到對應目錄並填寫內容。
3. 在本機執行測試與公開版檢查：
   ```bash
   pytest -q
   python scripts/check_public_release.py
   ```
4. 確認全部通過後提交 Pull Request，在說明中簡述卡片來源與適用領域即可！
