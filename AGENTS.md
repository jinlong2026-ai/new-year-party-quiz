# AGENTS.md — 維護規範

本專案是跨年同樂活動的靜態網頁遊戲（猜台劇 × 猜歌，3 套題庫、主持人選庫、計分）。任何人（或 agent）維護題庫與網頁時遵守以下規範。

## 題目查證（最重要）

- **不得捏造** YouTube 連結、影片 ID、時間戳、經典台詞、主演名單、發行年份。查不到就留 `null` 並標 `media_status: "to_verify"`／`verification_status: "candidate_needs_verification"`，不要用「看起來合理」的值填充。
- 劇名／歌名／歌手／年份須能合理確認才寫入候選清單；不確定者標待查證，寧可換一題有把握的。
- 經典台詞與迷因只寫廣為人知且有來源可查的（新聞、官方頻道、維基百科條目等）；`clue_text` 填入時同步把 `verification_status` 更新並在 `notes` 註明來源。
- 歌詞只可寫極短片段，優先改用「歌詞關鍵字提示」，避免大段歌詞重製。

## 媒體來源與版權

- 播放來源優先官方頻道（電視台、唱片公司、藝人官方 YouTube）；不使用盜錄、來路不明的搬運影片。
- 只嵌入／連結播放，**不把影片、音樂、劇照檔案本身 commit 進 repo**（自製示意圖除外）。
- 圖片題（劇照／迷因圖）同樣只連官方或可合法引用來源，並在 `media.source` 記錄出處。
- `media.start`／`media.end` 必須實際播放實測後才填；bridge／結尾前 10 秒題要確認段落真的落在該位置，結尾題以官方音源總長回推並實測。

## 答案保密

- 題庫 JSON 含答案；公開 repo／GitHub Pages 等於答案全公開。活動前不公開連結給參賽者，或採 private repo／本機版。
- 網頁 UI 在主持人按「揭曉」前不得顯示 `answer`／`acceptable_answers`，也不得把答案寫進圖片 alt、檔名或頁面標題。
- 提示（`hint`）只能給年代、類型等間接資訊，不得直接包含答案字詞。
- 手機搶答下發題目時只能送 `data/schema.md` 定義的公開欄位白名單；`answer`、`acceptable_answers`、`hint`、`media.url` 絕不送到玩家裝置，揭曉時才廣播答案文字。架構見 `docs/realtime-architecture.md`。

## 資料格式

- 欄位定義以 `data/schema.md` 為準；新增欄位先更新 schema 再改資料。
- `id` 全域唯一，核心題格式 `b{題庫編號}-q{兩位數}`、備用題 `b{題庫編號}-r{兩位數}`，題目刪除後不重用 id。
- **三套題庫每一套單獨約 2 小時**（不是三套合計）：每套核心 44 題（4 回合 × 11 題，44×2.5 分鐘＋開場頒獎 10 分鐘≈2 小時）＋備用加賽 6 題（`round: 5`、`reserve: true`，預設不計入核心流程，主持人啟用後接續）；換題時保持題型配比大致如 `docs/question-bank-plan.md`，核心與備用答案不得重複。
- 隊伍固定紅藍兩隊（紅隊／藍隊，配色固定、可改隊名）；呈現須同時帶隊名文字，不得只靠顏色辨識。
- JSON 使用 UTF-8、2 空格縮排、`ensure_ascii=False`（直接寫中文，不用 `\uXXXX`）。

## 驗證方式

- 每次修改題庫後執行：`python3 scripts/validate_banks.py`
  - 檢查三個 JSON 可解析、id 唯一、必要欄位齊全、型別與列舉值合法、每套題數與題型統計。
  - 驗證未通過不得 commit。
- 媒體填入後，逐題在瀏覽器實際播放一次確認起訖秒數與遮蔽效果，再標 `verified`。
- 網頁改版後以投影尺寸（1920×1080）與手機尺寸各檢查一次版面。
- 改 `server.py` 後執行 `python3 -m unittest discover -s tests -v`，全過才 commit；玩家 payload 只能送 `data/schema.md` 白名單欄位，測試含答案外洩檢查，不得移除。
