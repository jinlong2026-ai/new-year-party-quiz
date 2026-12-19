#!/usr/bin/env python3
"""驗證 data/banks/bank-*.json：可解析、id 唯一、必要欄位、題數與題型統計。"""
import collections
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
BANKS_DIR = ROOT / "data" / "banks"

TYPES = {
    "drama_clip", "drama_still", "drama_quote", "drama_meme",
    "music_intro", "music_lyrics", "music_bridge", "music_ending",
}
DIFFICULTIES = {"easy", "medium", "hard"}
MEDIA_STATUSES = {"to_verify", "verified"}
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
    if len(files) != 3:
        errors.append(f"預期 3 個題庫檔，實際 {len(files)} 個")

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
        if len(questions) != 50 or len(core) != 44 or len(reserve) != 6:
            errors.append(
                f"{path.name}: 題數 總{len(questions)}/核心{len(core)}/備用{len(reserve)}，"
                "預期核心 44＋備用 6＝50 題"
            )
        if doc.get("core_question_count") != len(core):
            errors.append(f"{path.name}: core_question_count 與實際核心題數不符")
        if doc.get("reserve_question_count") != len(reserve):
            errors.append(f"{path.name}: reserve_question_count 與實際備用題數不符")
        round_counts = collections.Counter(q.get("round") for q in questions)
        if round_counts != collections.Counter({1: 11, 2: 11, 3: 11, 4: 11, 5: 6}):
            errors.append(
                f"{path.name}: 回合題數 {dict(sorted(round_counts.items()))}，"
                "預期核心 4 回合 × 11 題＋備用加賽 6 題"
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
            type_counter[q.get("type")] += 1
            diff_counter[q.get("difficulty")] += 1
            round_counter[q.get("round")] += 1

        missing_types = TYPES - {q.get("type") for q in core}
        if missing_types:
            errors.append(f"{path.name}: 缺題型 {sorted(missing_types)}")

        print(f"== {path.name}（{doc.get('title')}）==")
        print(f"   題數：核心 {len(core)}＋備用 {len(reserve)}＝{len(questions)}")
        print(f"   題型：{dict(sorted(type_counter.items()))}")
        print(f"   難度：{dict(sorted(diff_counter.items()))}")
        print(f"   回合：{dict(sorted(round_counter.items()))}")
        print(f"   媒體已實測：{media_verified}/{len(questions)}")

    print(f"\n總題數：{len(seen_ids)}，id 唯一檢查完成。")
    if errors:
        print(f"\n驗證失敗，共 {len(errors)} 個問題：")
        for err in errors:
            print(f"  - {err}")
        return 1
    print("驗證通過：三套題庫 JSON 可解析、id 唯一、必要欄位齊全。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
