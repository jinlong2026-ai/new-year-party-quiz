# 題庫資料格式（schema）

每套題庫一個 JSON 檔：`data/banks/bank-{1..24}.json`。

## 檔案層級

| 欄位 | 型別 | 說明 |
|---|---|---|
| `bank_id` | string | `bank-1`～`bank-24` |
| `theme` | string | 主題題組（bank-9 起）才有：40 題、4 回合 × 10、無備用題；四選一干擾項只從同題組抽 |
| `title` | string | 題庫名稱（主持人選庫畫面顯示） |
| `target_duration_minutes` | number | 目標遊玩時間（120） |
| `question_count` | number | 總題數（90），須等於 `questions` 長度 |
| `core_question_count` | number | 核心題數（84） |
| `reserve_question_count` | number | 備用加賽題數（6，預設不啟用） |
| `status` | string | 整體狀態，如 `media_researched` |
| `questions` | array | 題目陣列，依遊玩順序排列 |

## 每題欄位

| 欄位 | 型別 | 必填 | 說明 |
|---|---|---|---|
| `id` | string | ✓ | 全域唯一，核心 `b{庫}-q{兩位數}`（如 `b1-q01`）、備用 `b{庫}-r{兩位數}`（如 `b1-r01`） |
| `bank` | string | ✓ | 所屬 `bank_id` |
| `round` | number | ✓ | 核心回合 1–4（每回合 21 題）；5 為備用加賽 |
| `reserve` | boolean | ✓ | `false` 核心題（預設出題）；`true` 備用加賽題（主持人啟用後接續，須與 `round: 5` 一致） |
| `type` | string | ✓ | 題型，見下表 |
| `prompt` | string | ✓ | 給玩家看的題目說明（不含答案） |
| `clue_text` | string \| null | ✓ | 台詞／迷因關鍵句／歌詞關鍵字提示；未查證前為 `null` |
| `media` | object | ✓ | 見下 |
| `media_status` | string | ✓ | `verified`（官方連結與起訖秒數已查證）／`needs_manual_check`（有官方來源與候選片段，確切秒數或來源身分待人工確認）／`not_found`（找不到可靠來源，url 須為 null）／`to_verify`（未查證） |
| `answer` | string | ✓ | 標準答案（劇名，或《歌名》—歌手） |
| `acceptable_answers` | string[] | ✓ | 可接受的其他答法（簡稱、英文名等） |
| `also_artists` | string[] |  | 翻唱題的原唱（bank-19）；玩家打原唱也算答對歌手，屬私有欄位，不下發手機 |
| `hint` | string | ✓ | 主持人可選的提示，不得含答案字詞 |
| `points` | number | ✓ | 基本分：easy 100／medium 200／hard 300 |
| `difficulty` | string | ✓ | `easy`／`medium`／`hard` |
| `year` | number \| null | ✓ | `null`＝未查證；劇首播年／歌發行年（候選階段為合理確認值，正式出題前複核） |
| `verification_status` | string | ✓ | `candidate_needs_verification`／`clue_source_checked_needs_media`／`verified` |
| `notes` | string | ✓ | 查證備註、來源、呈現注意事項 |
| `realtime` | object | ✓ | 手機搶答預留設定，見下 |

### `media` 物件

| 欄位 | 型別 | 說明 |
|---|---|---|
| `kind` | string | `video`／`image`／`audio`／`text`／`audio_or_text`／`image_or_video` |
| `url` | string \| null | 合法播放／圖片來源連結；未查證一律 `null`，禁止捏造 |
| `start` | number \| null | 播放起點秒數（實測後填） |
| `end` | number \| null | 播放終點秒數（實測後填） |
| `source` | string \| null | 來源說明（如官方頻道名稱） |
| `verified` | boolean | 是否已實際播放實測 |
| `reveal_start`／`reveal_end` | number | 揭曉播放副歌段起訖秒數（bank-9 起 60 秒；其他題庫約 30 秒） |

| `reveal_video` | boolean | `true`＝揭曉播副歌＋MV 畫面（bank-9 起必填，`reveal_start`～`reveal_end` 須 60 秒） |

### `lyrics_ref` 物件（bank-9 起的歌詞題）

歌詞有版權，不寫進題庫；只記來源與時間，下載腳本抓到本機 `media/lyrics/{question_id}.json`。

| 欄位 | 型別 | 說明 |
|---|---|---|
| `id` | number | LRCLIB 歌詞編號（`https://lrclib.net/api/get/{id}`） |
| `from`／`to` | number | 第一行與最後一行歌詞的時間（秒，歌詞時間軸，不是 MV 秒數） |

## 題型（`type`）

| 值 | 說明 | 媒體 |
|---|---|---|
| `drama_clip` | 台劇片段猜劇名 | video（遮劇名／台標） |
| `drama_still` | 台劇畫面／劇照猜劇名 | image |
| `drama_quote` | 經典台詞猜劇名 | audio_or_text |
| `drama_meme` | 八點檔迷因猜出處 | image_or_video |
| `drama_theme_song` | 主題曲猜劇：只播聲音猜劇名，歌名/歌手加分；`realtime.answer_parts[0]` 須為「劇名」 | audio |
| `music_intro` | 音樂前奏猜歌名＋歌手 | audio |
| `music_lyrics` | 歌詞關鍵字提示猜歌 | text |
| `music_bridge` | bridge 段落猜歌 | audio |
| `music_ending` | 結尾前 10 秒猜歌 | audio |
| `music_mv_muted` | MV 靜音猜歌：播放 MV 30 秒原畫面（不遮蔽、不馬賽克、字幕不遮）靠畫面猜 | video |
| `music_lyrics_text` | 歌詞大字卡猜歌：電視顯示 `clue_text` 歌詞片段 2–4 行（不含歌名），不播音訊；揭曉播放當局歌詞片段（大字卡歌詞實際唱段） | text |
| `music_chorus` | 副歌猜歌：播副歌約 30 秒（bank-9 起） | audio |
| `music_lyrics_zhuyin` | 副歌歌詞轉注音猜歌（bank-9 起，歌詞走 `lyrics_ref`） | text |
| `music_lyrics_english` | 副歌歌詞機器直翻英文猜歌（bank-9 起，歌詞走 `lyrics_ref`） | text |
| `music_emoji` | 表情符號猜歌：`clue_text` 為表情符號（bank-9 起） | text |

## 答案保密規則

- `answer`、`acceptable_answers`、`clue_text`（台詞題與歌詞大字卡題除外，線索本身即題目）**在主持人按揭曉前不得顯示**於畫面、檔名、alt 文字或頁面標題。
- `prompt` 與 `hint` 不得包含答案字詞。
- 公開部署（GitHub Pages）時 JSON 本身可被讀取，保密靠「活動前不公開連結」或改 private／本機版，見 README。

## 手機搶答：公開／私有欄位拆分

即時後端（見 `docs/realtime-architecture.md`）下發題目給玩家手機時，**只能送公開欄位**；答案欄位只留在主持人／伺服器端，揭曉時才廣播答案文字。實作時以白名單組裝玩家 payload，不得把整題物件直接序列化送出。

| 分類 | 欄位 | 說明 |
|---|---|---|
| 公開（可下發玩家手機） | `id`、`bank`、`round`、`reserve`、`type`、`prompt`、`points`、`difficulty`、`realtime.buzz_enabled`、`realtime.answer_parts`、`clue_text`（僅歌詞大字卡、注音、直翻英文、表情符號題） | 玩家只需知道題型、分數與搶答狀態 |
| 主持人投影專用 | `clue_text`、`media`（含 `url`／`start`／`end`） | 線索在投影畫面呈現；媒體 URL 可能含劇名／歌名，**不下發手機** |
| 私有（主持人／伺服器端） | `answer`、`acceptable_answers`、`hint`、`year`、`verification_status`、`notes`、`media_status` | 揭曉前絕不送到玩家裝置；`hint` 由主持人決定是否口頭給出 |

玩家 payload 範例（伺服器組裝）：

```json
{
  "question_id": "b1-q01",
  "round": 1,
  "type": "music_intro",
  "prompt": "播放音樂前奏，請猜歌名與歌手。",
  "points": 100,
  "answer_parts": ["歌名", "歌手"],
  "buzz_state": "open"
}
```

### `realtime` 物件

| 欄位 | 型別 | 說明 |
|---|---|---|
| `buzz_enabled` | boolean | 本題是否開放手機搶答 |
| `lockout_seconds` | number | 答錯後該玩家／該隊鎖定秒數（或至本題結束，取先到者） |
| `answer_parts` | string[] | 答案組成：台劇題 `["劇名"]`，音樂題 `["歌名", "歌手"]`（決定要不要另外判定歌手） |


## 媒體與本機快取

- `media.kind`：`video`／`image`／`audio`／`text`。一般音樂題與 `drama_theme_song` 一律 `audio`，只播聲音；`music_mv_muted` 為 `video`，靜音原畫面播放不遮蔽；`music_lyrics_text` 為 `text`，只顯示歌詞，`media.url`／`reveal_start`／`reveal_end` 供揭曉當局歌詞片段音訊。
- `drama_still` 若 `media.url` 為 YouTube 連結，`media.start` 為截圖幀秒數，下載腳本抽該幀並遮蔽。
- `media.start`／`end` 為已查證片段起訖秒數；查證依據（字幕時間、音訊段落分析、抽幀、觀看數等）與遮蔽方式寫在 `notes`，來源頻道寫在 `media.source`。
- 本機媒體：`scripts/download_media.py` 依題型下載處理到 `media/audio-only|video-masked|stills-masked|reveal/{question_id}.{ext}`（`.gitignore` 排除，不得提交）；伺服器只播本機檔（已剪片段、從 0 起算），未下載顯示「尚未下載」提示、不嵌入 YouTube，揭曉後才顯示來源連結。媒體檔需主持人 token 存取。
- 外語破億歌在 `notes` 記錄查證日期與觀看數；動漫歌 `answer_parts` 可為「歌名＋歌手」或「動畫作品名」。
- 七套題庫 `bank-1`～`bank-8`（bank-6 純音樂挑戰，中西日；bank-7 年代金曲 2000–2026，回合依年代分組）（bank-4 為測試組，9 種題型全齊、難度易到中）；套間可重複、套內答案不重複。
