#!/usr/bin/env python3
"""驗證 data/banks/bank-*.json：可解析、id 唯一、必要欄位、題數與題型統計。"""
import collections
import json
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
BANKS_DIR = ROOT / "data" / "banks"

TYPES = {
    "drama_clip", "drama_still", "drama_quote", "drama_meme",
    "music_intro", "music_lyrics", "music_bridge", "music_ending",
    "music_mv_muted", "music_lyrics_text",
    "drama_theme_song",
}
DIFFICULTIES = {"easy", "medium", "hard"}
MEDIA_STATUSES = {"to_verify", "verified", "needs_manual_check",
                  "not_found"}
REQUIRED = [
    "id", "bank", "round", "reserve", "type", "prompt", "clue_text", "media",
    "media_status", "answer", "acceptable_answers", "hint", "points",
    "difficulty", "year", "verification_status", "notes", "realtime",
]
MEDIA_REQUIRED = ["kind", "url", "start", "end", "source", "verified"]


def main() -> int:
    errors: list[str] = []
    seen_ids: dict[str, str] = {}
    files = sorted(BANKS_DIR.glob("bank-*.json"))
    if len(files) != 8:
        errors.append(f"預期 8 個題庫檔，實際 {len(files)} 個")

    for path in files:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{path.name}: JSON 解析失敗：{exc}")
            continue

        questions = doc.get("questions")
        if not isinstance(questions, list):
            errors.append(f"{path.name}: questions 不是陣列")
            continue
        if doc.get("question_count") != len(questions):
            errors.append(
                f"{path.name}: question_count={doc.get('question_count')} "
                f"與實際題數 {len(questions)} 不符"
            )
        core = [q for q in questions if not q.get("reserve")]
        reserve = [q for q in questions if q.get("reserve")]
        if len(questions) != 90 or len(core) != 84 or len(reserve) != 6:
            errors.append(
                f"{path.name}: 題數 總{len(questions)}/核心{len(core)}/備用{len(reserve)}，"
                "預期核心 84＋備用 6＝90 題"
            )
        if doc.get("core_question_count") != len(core):
            errors.append(f"{path.name}: core_question_count 與實際核心題數不符")
        if doc.get("reserve_question_count") != len(reserve):
            errors.append(f"{path.name}: reserve_question_count 與實際備用題數不符")
        round_counts = collections.Counter(q.get("round") for q in questions)
        if round_counts != collections.Counter({1: 21, 2: 21, 3: 21, 4: 21, 5: 6}):
            errors.append(
                f"{path.name}: 回合題數 {dict(sorted(round_counts.items()))}，"
                "預期核心 4 回合 × 21 題＋備用加賽 6 題"
            )
        for q in questions:
            if bool(q.get("reserve")) != (q.get("round") == 5):
                errors.append(f"{path.name} {q.get('id')}: reserve 須與 round 5 一致")
        answers = [q.get("answer") for q in questions]
        if len(set(answers)) != len(answers):
            errors.append(f"{path.name}: 有重複答案（核心與備用不得重複）")

        type_counter: collections.Counter = collections.Counter()
        diff_counter: collections.Counter = collections.Counter()
        round_counter: collections.Counter = collections.Counter()
        media_verified = 0
        media_status_counter = collections.Counter()

        for q in questions:
            qid = q.get("id", "<缺 id>")
            for field in REQUIRED:
                if field not in q:
                    errors.append(f"{path.name} {qid}: 缺欄位 {field}")
            if qid in seen_ids:
                errors.append(f"id 重複：{qid}（{seen_ids[qid]} 與 {path.name}）")
            seen_ids[qid] = path.name
            if q.get("bank") != doc.get("bank_id"):
                errors.append(f"{path.name} {qid}: bank 與檔案 bank_id 不符")
            if q.get("type") not in TYPES:
                errors.append(f"{path.name} {qid}: 未知題型 {q.get('type')}")
            # 大字卡/大面積文字需遮蔽的片段不得入庫（遮了看不到畫面）
            notes = (q.get("notes") or "").split("（取代原")[0]
            for bad in ("大字卡", "遮中右", "遮中左", "下三分之一", "遮下緣",
                        "劇名大字須遮蔽", "下方粉色", "上下粉色邊條",
                        "下緣片頭曲字卡", "遮字幕並評估"):
                if bad in notes:
                    errors.append(f"{path.name} {qid}: 片段含大面積文字（{bad}），"
                                  "須換乾淨片段，不得靠遮蔽出題")
            if q.get("difficulty") not in DIFFICULTIES:
                errors.append(f"{path.name} {qid}: 未知難度 {q.get('difficulty')}")
            if q.get("media_status") not in MEDIA_STATUSES:
                errors.append(f"{path.name} {qid}: 未知 media_status {q.get('media_status')}")
            if not isinstance(q.get("acceptable_answers"), list) or not q["acceptable_answers"]:
                errors.append(f"{path.name} {qid}: acceptable_answers 須為非空陣列")
            media = q.get("media") or {}
            for field in MEDIA_REQUIRED:
                if field not in media:
                    errors.append(f"{path.name} {qid}: media 缺欄位 {field}")
            if media.get("verified"):
                media_verified += 1
                if not media.get("url"):
                    errors.append(f"{path.name} {qid}: media.verified=true 但 url 為空")
            if q.get("media_status") == "verified" and not media.get("url"):
                errors.append(f"{path.name} {qid}: media_status=verified 但 url 為空")
            if q.get("media_status") == "not_found" and media.get("url"):
                errors.append(f"{path.name} {qid}: media_status=not_found 但 url 非空")
            start, end = media.get("start"), media.get("end")
            limit = (45 if str(q.get("type", "")).startswith("music")
                     or q.get("type") == "drama_theme_song"
                     else 20 if q.get("type") in ("drama_meme", "drama_clip")
                     else 15)  # meme/clip 20秒確保笑點演完
            if (start is not None and end is not None
                    and q.get("type") != "drama_still"
                    and end - start > limit):
                errors.append(f"{path.name} {qid}: 片段長度 {end-start} 秒"
                              f"超過上限 {limit} 秒，須修剪斷在關鍵畫面/台詞")
            total = re.search(r"影片總長\s*(\d+)\s*秒", q.get("notes") or "")
            if end is not None and total and end > int(total.group(1)):
                errors.append(f"{path.name} {qid}: media end {end} 超過"
                              f"影片總長 {total.group(1)} 秒"
                              "（結尾題延長須往前取，不得往後延）")
            if start is not None and end is not None and not start < end:
                errors.append(f"{path.name} {qid}: media start 須小於 end")
            if q.get("type") == "drama_theme_song" and \
                    q["realtime"].get("answer_parts", [None])[0] != "劇名":
                errors.append(f"{path.name} {qid}: 主題曲猜劇 answer_parts 首項須為劇名")
            if q.get("type") == "music_mv_muted":
                if media.get("kind") != "video":
                    errors.append(f"{path.name} {qid}: MV靜音題 media.kind 須為 video")
                if start is None or end is None or not (25 <= end - start <= 35):
                    errors.append(f"{path.name} {qid}: MV靜音題片段須約30秒")
                if "不遮蔽" not in (q.get("notes") or ""):
                    errors.append(f"{path.name} {qid}: MV靜音題 notes 須註明不遮蔽原畫面播放")
            if q.get("type") == "music_lyrics_text":
                clue = q.get("clue_text") or ""
                lines = [ln for ln in clue.splitlines() if ln.strip()]
                if media.get("kind") != "text":
                    errors.append(f"{path.name} {qid}: 歌詞大字卡題 media.kind 須為 text")
                if not (2 <= len(lines) <= 4):
                    errors.append(f"{path.name} {qid}: 歌詞大字卡 clue_text 須為2-4行")
                title = re.search(r"《([^》]+)》", q.get("answer") or "")
                if title and title.group(1) in clue:
                    errors.append(f"{path.name} {qid}: 歌詞大字卡 clue_text 不得含歌名")
                rs, re_ = media.get("reveal_start"), media.get("reveal_end")
                if rs is None or re_ is None:
                    errors.append(f"{path.name} {qid}: 歌詞大字卡題須有當局歌詞揭曉段 reveal_start/end")
                elif not (10 <= re_ - rs <= 30):
                    errors.append(f"{path.name} {qid}: 歌詞大字卡當局歌詞揭曉段須約15-30秒")
                if "當局歌詞" not in (q.get("notes") or ""):
                    errors.append(f"{path.name} {qid}: 歌詞大字卡 notes 須註明揭曉播放當局歌詞片段")
            media_status_counter[q.get("media_status")] += 1
            type_counter[q.get("type")] += 1
            diff_counter[q.get("difficulty")] += 1
            round_counter[q.get("round")] += 1

        present = {q.get("type") for q in questions}
        if doc.get("bank_id") == "bank-4":
            missing_types = (TYPES - {"music_mv_muted", "music_lyrics_text"}) - present
            if missing_types:
                errors.append(f"{path.name}: 測試組缺題型 {sorted(missing_types)}")
        elif doc.get("bank_id") == "bank-8":
            missing_types = {"music_intro", "music_mv_muted", "music_lyrics",
                             "music_lyrics_text", "music_bridge",
                             "music_ending"} - present
            if missing_types:
                errors.append(f"{path.name}: 純猜歌題庫缺題型 {sorted(missing_types)}")
            if any(not t.startswith("music") for t in present):
                errors.append(f"{path.name}: 純猜歌題庫不得含非音樂題型")

        print(f"== {path.name}（{doc.get('title')}）==")
        print(f"   題數：核心 {len(core)}＋備用 {len(reserve)}＝{len(questions)}")
        print(f"   題型：{dict(sorted(type_counter.items()))}")
        print(f"   難度：{dict(sorted(diff_counter.items()))}")
        print(f"   回合：{dict(sorted(round_counter.items()))}")
        print(f"   媒體已實測：{media_verified}/{len(questions)}"
              f" 狀態：{dict(sorted(media_status_counter.items()))}")

    print(f"\n總題數：{len(seen_ids)}，id 唯一檢查完成。")
    if errors:
        print(f"\n驗證失敗，共 {len(errors)} 個問題：")
        for err in errors:
            print(f"  - {err}")
        return 1
    print("驗證通過：八套題庫 JSON 可解析、id 唯一、必要欄位齊全。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
