#!/usr/bin/env python3
"""下載題庫 YouTube 片段並依題型處理遮蔽，存到本機 media/ 分類資料夾。

為什麼要下載：許多官方影片停用嵌入（主持人頁會顯示「無法播放這部影片」），
且 YouTube 標題／畫面 logo 會露劇名答案。因此改為事前下載、處理後本機播放。

資料夾結構（檔名一律用題目 id，不露答案）：
    media/audio-only/     猜歌／主題曲猜劇：只抽音訊（.m4a），主持人頁遮罩播放
    media/video-masked/   台劇片段／迷因／台詞：裁切片段＋遮蔽上方 logo/劇名（下方字幕保留）（.mp4）；MV靜音題同資料夾但原畫面不遮蔽、去音軌
    media/stills-masked/  截圖題：抽幀＋遮蔽（.jpg）
    media/reveal/         揭曉用未遮蔽版影片／截圖（.mp4/.jpg），揭曉後才顯示
    media/lyrics/         歌詞類題目的歌詞／注音文字（.json，依題目 lyrics_ref 從 LRCLIB 抓）
    media/raw/            原始下載片段（--keep-raw 才保留，預設處理後刪除）
    media/manifest.json   每題狀態／檔案／失敗原因（可續跑）

遮蔽預設（可用 --mask 與 --mask-region 覆寫，題目 notes 的提示會自動加區）：
    左上與右上 logo 小角＋上方劇名帶，遮蔽總面積不超過畫面 20%。
    下方不遮（保留字幕，劇名大多在上方）；notes 出現「左右邊欄」「遮中右」
    等提示時自動加遮該區，下方遮蔽只在 --mask-region 明確指定時才做。

需求：yt-dlp（pip install -r requirements.txt）與 ffmpeg（系統套件管理安裝）。

用法範例：
    python3 scripts/download_media.py --bank bank-4        # 先下載測試組
    python3 scripts/download_media.py --bank all           # 五套全下
    python3 scripts/download_media.py --bank bank-1 --type drama_clip,drama_meme
    python3 scripts/download_media.py --only b4-q01,b4-q02,b4-q14
    python3 scripts/download_media.py --bank bank-4 --dry-run
    python3 scripts/download_media.py --bank bank-4 --force        # 重載：先刪舊檔再下載
    python3 scripts/download_media.py --bank bank-4 --keep-raw     # 保留原始片段
    python3 scripts/download_media.py --only b4-q01 --mask corners # 只遮上方兩角
    python3 scripts/download_media.py --only b4-q01 --mask-region b4-q01:0.55,0.3,0.45,0.4

已完成的題目預設跳過（可中斷續跑）；--force 重載時先刪除原本的處理檔/揭曉檔/raw，再重新下載處理。下載的版權影音只供活動現場使用，
media/ 已列入 .gitignore，**不要 commit 進公開 repo**。
"""
import argparse
import concurrent.futures
import json
import pathlib
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from quiz_text import hide_title  # noqa: E402

BANKS_DIR = ROOT / "data" / "banks"
MEDIA_DIR = ROOT / "media"
DIRS = {
    "audio": MEDIA_DIR / "audio-only",
    "video": MEDIA_DIR / "video-masked",
    "still": MEDIA_DIR / "stills-masked",
    "reveal": MEDIA_DIR / "reveal",
    "raw": MEDIA_DIR / "raw",
    "lyrics": MEDIA_DIR / "lyrics",
}
MUSIC_TYPES = {"music_intro", "music_lyrics", "music_chorus", "music_bridge",
               "music_ending", "drama_theme_song"}
# bank-8 新題型：MV 靜音（影片原畫面、不遮蔽）與歌詞大字卡（只下揭曉當局歌詞片段音訊）
VIDEO_TYPES = {"drama_clip", "drama_meme", "drama_quote", "music_mv_muted"}
TEXT_TYPES = {"music_lyrics_text", "music_lyrics_zhuyin",
              "music_lyrics_english", "music_emoji"}
ALL_TYPES = MUSIC_TYPES | VIDEO_TYPES | TEXT_TYPES | {"drama_still"}

# 遮蔽區以畫面比例表示 (x, y, w, h)，0~1。下方一律不遮（保留字幕），劇名/logo 大多在上方。
MASK_VERSION = 4  # 遮蔽邏輯版本；舊版檔案重跑時自動刪除重做
MASK_MAX_AREA = 0.20  # 遮蔽總面積上限：畫面的 20%，超過自動縮小
MASK_PRESETS = {
    # 預設：左右上小角＋上方薄帶（聯集約 10%，必要最小範圍，畫面不要遮太多）
    "default": [(0.0, 0.0, 0.24, 0.14), (0.76, 0.0, 0.24, 0.14),
                (0.0, 0.0, 1.0, 0.07)],
    # 只遮上方兩小角（約 5%）
    "corners": [(0.0, 0.0, 0.22, 0.12), (0.78, 0.0, 0.22, 0.12)],
    # 上方加強遮蔽（劇名較明顯時用，約 13%），下方仍保留字幕
    "full": [(0.0, 0.0, 0.28, 0.16), (0.72, 0.0, 0.28, 0.16),
             (0.0, 0.0, 1.0, 0.10)],
    "none": [],
}


def mask_area(regions):
    """遮蔽聯集面積比例（200x200 格點估算）。"""
    n = 200
    covered = 0
    for gy in range(n):
        y = (gy + 0.5) / n
        row = [(x, x + w) for x, ry, w, h in regions if ry <= y < ry + h]
        if not row:
            continue
        for gx in range(n):
            x = (gx + 0.5) / n
            if any(a <= x < b for a, b in row):
                covered += 1
    return covered / (n * n)


def cap_mask_area(regions, max_area=MASK_MAX_AREA):
    """總遮蔽超過上限時，逐步縮小最大區塊（先縮高、再縮寬）到上限內。"""
    regions = [list(r) for r in regions]
    while regions and mask_area(regions) > max_area:
        # 縮小優先序：全寬上方帶 → 上方 logo 角 → 其他；邊欄直條最後才動
        def prio(k):
            x, y, w, h = regions[k]
            if w >= 0.9: return 0
            if y == 0 and h < 0.3 and w < 0.5: return 1
            if h >= 0.9: return 3
            return 2
        i = min(range(len(regions)), key=lambda k: (prio(k), -regions[k][2] * regions[k][3]))
        x, y, w, h = regions[i]
        if h > 0.04:
            regions[i][3] = round(h * 0.8, 4)
        elif w > 0.04:
            regions[i][2] = round(w * 0.8, 4)
            if x > 0.5:  # 右側區塊縮寬時貼齊右邊
                regions[i][0] = round(x + w - regions[i][2], 4)
        else:
            regions.pop(i)
    return [tuple(r) for r in regions]


def category(qtype):
    if qtype in MUSIC_TYPES:
        return "audio"
    if qtype in TEXT_TYPES:
        return "text"
    if qtype == "drama_still":
        return "still"
    return "video"


def lyrics_reveal_segment(q):
    """歌詞大字卡揭曉段：當局歌詞實際唱段，前後各留約2秒緩衝。"""
    m = q.get("media") or {}
    rs, re_ = m.get("reveal_start"), m.get("reveal_end")
    if rs is None or re_ is None:
        return None
    return max(0, rs - 2), re_ + 2


def target_path(q):
    cat = category(q["type"])
    if cat == "text":  # 歌詞大字卡不需題目媒體，只下揭曉當局歌詞片段音訊
        return DIRS["reveal"] / f"{q['id']}.m4a"
    ext = {"audio": ".m4a", "video": ".mp4", "still": ".jpg"}[cat]
    return DIRS[cat] / f"{q['id']}{ext}"


def reveal_path(q):
    cat = category(q["type"])
    if cat == "text":
        return DIRS["reveal"] / f"{q['id']}.m4a"
    if cat == "audio":
        return DIRS["reveal"] / f"{q['id']}.m4a" if (q.get("media") or {}).get("reveal_start") is not None else None
    return DIRS["reveal"] / f"{q['id']}{'.jpg' if cat == 'still' else '.mp4'}"


LYRICS_VERSION = 2  # 遮歌名邏輯版本；舊版歌詞檔重跑時自動重抓


def lyrics_ready(q):
    try:
        data = json.loads(lyrics_path(q).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return data.get("version") == LYRICS_VERSION


def lyrics_path(q):
    return DIRS["lyrics"] / f"{q['id']}.json"


def wants_reveal_video(q):
    """media.reveal_video：揭曉改播副歌＋MV 畫面（bank-9 起）。"""
    m = q.get("media") or {}
    return bool(m.get("reveal_video")) and m.get("reveal_start") is not None


def parse_lrc(text):
    out = []
    for line in (text or "").splitlines():
        m = re.match(r"\[(\d+):(\d+(?:\.\d+)?)\]\s*(.*)$", line)
        if m and m.group(3).strip():
            out.append((int(m.group(1)) * 60 + float(m.group(2)),
                        m.group(3).strip()))
    return out


def to_traditional(text):
    """LRCLIB 的中文歌詞常是簡體，轉成繁體再顯示、再遮歌名。"""
    if re.search(r"[ぁ-んァ-ヶ가-힣]", text):
        return text
    from opencc import OpenCC
    return OpenCC("s2tw").convert(text)


def to_zhuyin(line):
    from pypinyin import Style, pinyin
    return " ".join(p[0].strip() for p in pinyin(line, style=Style.BOPOMOFO)
                    if p[0].strip())


def to_english(lines):
    """用 MyMemory 公開翻譯 API 逐行機器直翻；故意保留生硬的翻譯語感。"""
    text = "".join(lines)
    source = ("ja" if re.search(r"[ぁ-んァ-ヶ]", text)
              else "ko" if re.search(r"[가-힣]", text) else "zh-TW")
    out = []
    for line in lines:
        query = urllib.parse.urlencode({"q": line, "langpair": f"{source}|en"})
        data = json.loads(urllib.request.urlopen(
            f"https://api.mymemory.translated.net/get?{query}",
            timeout=30).read())
        if str(data.get("responseStatus")) != "200":
            raise ValueError(f"翻譯失敗：{data.get('responseDetails')}")
        # 優先用機器翻譯結果；其他結果可能是別人貼的翻譯記憶
        machine = [m["translation"] for m in data.get("matches") or []
                   if m.get("created-by") == "MT!"]
        out.append((machine or [data["responseData"]["translatedText"]])[0])
    return out


def fetch_lyrics(q):
    """依 lyrics_ref 抓歌詞片段存本機；歌詞不寫進題庫 JSON、不進 repo。"""
    ref = q["lyrics_ref"]
    req = urllib.request.Request(
        f"https://lrclib.net/api/get/{int(ref['id'])}",
        headers={"User-Agent": "party-quiz-prep v1.0"})
    data = json.loads(urllib.request.urlopen(req, timeout=30).read())
    original = [s for t, s in parse_lrc(data.get("syncedLyrics"))
                if ref["from"] - 0.05 <= t <= ref["to"] + 0.05]
    if not original:
        raise ValueError("指定時間內找不到歌詞")
    original = to_traditional("\n".join(original)).split("\n")
    title = re.search(r"《([^》]+)》", q["answer"]).group(1)
    lines = [hide_title(s, title) for s in original]
    out = {"version": LYRICS_VERSION, "original": original, "lines": lines}
    if q["type"] == "music_lyrics_zhuyin":
        out["zhuyin"] = [to_zhuyin(s) for s in lines]
    elif q["type"] == "music_lyrics_english":
        out["english"] = [hide_title(s, title) for s in to_english(lines)]
    lyrics_path(q).write_text(json.dumps(out, ensure_ascii=False, indent=2),
                              encoding="utf-8")


def is_youtube(url):
    return bool(url) and ("youtube.com/" in url or "youtu.be/" in url)


def ytdlp_cmd():
    exe = shutil.which("yt-dlp")
    if exe:
        return [exe]
    # pip install 後不在 PATH 時退回模組方式
    probe = subprocess.run([sys.executable, "-m", "yt_dlp", "--version"],
                           capture_output=True)
    if probe.returncode == 0:
        return [sys.executable, "-m", "yt_dlp"]
    return None


def mask_regions(q, preset, overrides):
    """依 preset + notes 提示 + CLI 覆寫，算出遮蔽區清單（比例座標）。"""
    if q.get("type") == "music_mv_muted":
        return []  # MV 靜音題原畫面播放，不遮蔽、不馬賽克，字幕也不遮
    regions = list(MASK_PRESETS[preset])
    notes = q.get("notes") or ""
    # 題庫 JSON 未來可直接指定 media.mask: [[x,y,w,h],...]，優先於 preset
    custom = (q.get("media") or {}).get("mask")
    if custom:
        regions = [tuple(r) for r in custom]
    # 下方不自動遮（保留字幕）；左下/右下 logo 等特殊情況用 --mask-region 指定
    if any(k in notes for k in ("邊欄", "裁左右", "模糊邊")):
        regions += [(0.0, 0.0, 0.04, 1.0), (0.96, 0.0, 0.04, 1.0)]
    if "右側" in notes and ("直式" in notes or "小字" in notes or "預告" in notes):
        regions.append((0.94, 0.0, 0.06, 1.0))
    if "左側" in notes and ("直式" in notes or "小字" in notes):
        regions.append((0.0, 0.0, 0.06, 1.0))
    if "遮中右" in notes:
        regions.append((0.55, 0.18, 0.40, 0.22))  # 中右大字卡，小範圍遮
    if "上方" in notes and ("大字" in notes or "劇名" in notes or "logo" in notes):
        regions.append((0.0, 0.0, 1.0, 0.10))  # 上方薄帶，必要最小
    regions += overrides.get(q["id"], [])
    # 去重、夾在 0~1
    seen, out = set(), []
    for x, y, w, h in regions:
        r = (round(max(0, min(x, 1)), 4), round(max(0, min(y, 1)), 4),
             round(max(0, min(w, 1)), 4), round(max(0, min(h, 1)), 4))
        if r[2] > 0 and r[3] > 0 and r not in seen:
            seen.add(r)
            out.append(r)
    return cap_mask_area(out)


def mask_filter(regions):
    """產生 ffmpeg drawbox 遮蔽濾鏡（深色不透明塊＋金邊，投影清楚）。"""
    parts = []
    for x, y, w, h in regions:
        parts.append(
            f"drawbox=x=iw*{x}:y=ih*{y}:w=iw*{w}:h=ih*{h}"
            ":color=0x0a1030@1:t=fill")
    return ",".join(parts) if parts else "null"


def run(cmd, dry_run=False):
    print("  $", " ".join(str(c) for c in cmd))
    if dry_run:
        return True, ""
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-3:]
        return False, " | ".join(tail)
    return True, ""


def music_filter(seconds):
    """音樂片段統一音量（各官方影片音量差很多），頭尾淡入淡出。"""
    parts = ["loudnorm=I=-16:TP=-1.5:LRA=11", "afade=t=in:d=0.3"]
    if seconds and seconds > 3:
        parts.append(f"afade=t=out:st={seconds - 1.2:g}:d=1.2")
    return ["-af", ",".join(parts), "-ar", "48000"]


def download_raw(q, ytdlp, dry_run):
    """下載起訖片段到 media/raw/{id}.mp4（音訊題下 bestaudio 原始檔）。

    用 --download-sections 只下需要的秒數（長片不整支下載），
    --force-keyframes-at-cuts 確保切點準確。截圖題下該秒起 3 秒。
    """
    media = q["media"]
    url, start, end = media.get("url"), media.get("start"), media.get("end")
    cat = category(q["type"])
    if cat == "still":
        sec_start = start or 0
        section = f"*{sec_start}-{sec_start + 3}"
    elif start is not None and end is not None:
        if cat == "text" and lyrics_reveal_segment(q):
            lo, hi = lyrics_reveal_segment(q)
        else:
            rs, re_ = media.get("reveal_start"), media.get("reveal_end")
            lo = min(start, rs) if rs is not None else start
            hi = max(end, re_) if re_ is not None else end
        section = f"*{lo}-{hi}"
    elif start is not None:
        section = f"*{start}-inf"
    else:
        section = None
    raw = DIRS["raw"] / f"{q['id']}{'.m4a' if cat in ('audio', 'text') else '.mp4'}"
    cmd = [*ytdlp, "--no-playlist", "--no-warnings",
           "--download-sections", section, "--force-keyframes-at-cuts"] \
        if section else [*ytdlp, "--no-playlist", "--no-warnings"]
    if cat in ("audio", "text"):
        cmd += ["-f", "ba[ext=m4a]/ba/b"]
    else:
        cmd += ["-f", "bv*[height<=720][ext=mp4]+ba[ext=m4a]"
                       "/b[height<=720][ext=mp4]/bv*[height<=720]+ba/b",
                "--merge-output-format", "mp4"]
    cmd += ["-o", str(raw), url]
    ok, err = run(cmd, dry_run)
    if dry_run:
        return raw, True, ""
    if not ok:  # YouTube 偶爾回 403，稍等再試一次
        time.sleep(8)
        ok, err = run(cmd)
    if not ok or not raw.exists():
        # yt-dlp 可能產出不同副檔名，找同 id 檔案改名
        cands = [p for p in DIRS["raw"].glob(f"{q['id']}.*")
                 if p.suffix not in (".part", ".ytdl")]
        if cands:
            cands[0].rename(raw)
            return raw, True, ""
        return raw, False, err or "yt-dlp 下載失敗"
    return raw, True, ""


def delete_existing(q):
    """重載前先刪除原本檔案：處理檔、揭曉檔與 raw 殘檔，避免新舊混雜。"""
    removed = []
    candidates = [target_path(q), reveal_path(q)]
    candidates += list(DIRS["raw"].glob(f"{q['id']}.*"))
    candidates += list(DIRS["raw"].glob(f"{q['id']}-src*"))
    candidates += list(DIRS["raw"].glob(f"{q['id']}-reveal*"))
    # 題型改過時，舊題型資料夾裡的檔案也要清掉，否則伺服器會播到舊檔
    candidates += [DIRS["audio"] / f"{q['id']}.m4a",
                   DIRS["video"] / f"{q['id']}.mp4",
                   DIRS["still"] / f"{q['id']}.jpg"]
    candidates += [DIRS["reveal"] / f"{q['id']}.mp4", lyrics_path(q)]
    for path in candidates:
        if path and path.exists():
            path.unlink()
            removed.append(str(path.relative_to(ROOT)))
    if removed:
        print(f"{q['id']}: 重載前先刪除舊檔 {', '.join(removed)}")
    return removed


def process_question(q, args, ytdlp, overrides, manifest_entry=None):
    """一般題走 process_clip；揭曉要播 MV 副歌或需歌詞檔的題目在此分段處理。"""
    if not wants_reveal_video(q) and not q.get("lyrics_ref"):
        return process_clip(q, args, ytdlp, overrides, manifest_entry)
    media = q["media"]
    is_text = category(q["type"]) == "text"
    reveal = DIRS["reveal"] / f"{q['id']}.mp4"
    segment = [media.get("start"), media.get("end"), media["reveal_start"],
               media["reveal_end"], media["url"], q.get("lyrics_ref")]
    # 秒數或來源改過就重做，不用記得加 --force
    redo = args.force or (manifest_entry or {}).get("segment") != segment
    detail = {"segment": segment, "file": None, "reveal_file": None}
    if args.dry_run:
        clue = ("歌詞 LRCLIB" if q.get("lyrics_ref") else "文字" if is_text
                else f"{media.get('start')}-{media.get('end')}")
        print(f"{q['id']} {q['type']}：[dry-run] 題目 {clue}，"
              f"揭曉 MV {media['reveal_start']}-{media['reveal_end']} {media['url']}")
        return "ok", {**detail, "dry_run": True}
    if redo:
        delete_existing(q)
    did_work, errors = False, []
    if q.get("lyrics_ref") and not lyrics_ready(q):
        did_work = True
        try:
            fetch_lyrics(q)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"歌詞下載失敗：{exc}")
    if not is_text:
        clip = {**q, "media": {k: v for k, v in media.items()
                               if not k.startswith("reveal_")}}
        clip_args = type(args)(**{**vars(args), "force": False,
                                  "no_reveal": True})
        status, clip_detail = process_clip(
            clip, clip_args, ytdlp, overrides,
            {"mask_version": MASK_VERSION,
             "segment": [media.get("start"), media.get("end")]})
        did_work = did_work or status != "skipped"
        if status == "failed":
            errors.append(clip_detail.get("error"))
        detail["file"] = clip_detail.get("file")
    if not args.no_reveal and not reveal.exists():
        did_work = True
        lo, hi = media["reveal_start"], media["reveal_end"]
        part = {**q, "id": f"{q['id']}-reveal", "type": "music_mv_muted",
                "media": {"url": media["url"], "start": lo, "end": hi}}
        raw, ok, err = download_raw(part, ytdlp, dry_run=False)
        if ok:
            ok, err = run(["ffmpeg", "-y", "-i", str(raw), "-t", str(hi - lo),
                           "-c:v", "libx264", "-preset", "veryfast",
                           "-crf", "20", "-pix_fmt", "yuv420p",
                           *music_filter(hi - lo),
                           "-c:a", "aac", "-b:a", "160k",
                           "-movflags", "+faststart", str(reveal)])
        if not args.keep_raw:
            raw.unlink(missing_ok=True)
        if not ok:
            reveal.unlink(missing_ok=True)
            errors.append(f"揭曉影片：{err}")
    if reveal.exists():
        detail["reveal_file"] = str(reveal.relative_to(ROOT))
    if errors:
        return "failed", {**detail, "error": "；".join(str(e) for e in errors)}
    return ("ok" if did_work else "skipped"), detail


def process_clip(q, args, ytdlp, overrides, manifest_entry=None):
    """回傳 (status, detail_dict)。status: ok/skipped/failed/no_url"""
    media = q.get("media") or {}
    url = media.get("url")
    target = target_path(q)
    reveal = reveal_path(q)
    rel = lambda p: str(p.relative_to(ROOT)) if p else None  # noqa: E731
    if not url:
        return "no_url", {"file": None, "error": "題目無媒體連結"}
    done = target.exists() and (reveal is None or args.no_reveal
                                or reveal.exists())
    # 舊版遮蔽（manifest 無版本或版本較舊）自動重做，不用記得加 --force
    stale_mask = (done and category(q["type"]) != "audio"
                  and q["type"] != "music_mv_muted"
                  and ((manifest_entry or {}).get("mask_version") != MASK_VERSION
                       or (manifest_entry or {}).get("segment")
                       != [media.get("start"), media.get("end")]))
    if stale_mask and not args.force:
        print(f"{q['id']}: 舊版遮蔽/片段，自動刪除重做")
        args = type(args)(**{**vars(args), "force": True})
    if done and not args.force:
        print(f"{q['id']}: 已完成 {rel(target)}，跳過（--force 重做）")
        return "skipped", {"mask_version": MASK_VERSION, "segment": [media.get("start"), media.get("end")], "file": rel(target),
                           "reveal_file": rel(reveal) if reveal
                           and reveal.exists() else None}
    if args.force and not args.dry_run:
        delete_existing(q)
    cat = category(q["type"])
    regions = mask_regions(q, args.mask, overrides) if cat not in ("audio", "text") else []
    print(f"{q['id']} {q['type']} -> {rel(target)}"
          + (f"（遮蔽 {len(regions)} 區）" if regions else ""))
    if args.dry_run:
        if args.force:
            print("  [dry-run] 會先刪除舊檔再重載")
        print(f"  [dry-run] 下載 {url} start={media.get('start')} "
              f"end={media.get('end')}，處理方式={cat}"
              + (f"，遮蔽區={regions}" if regions else ""))
        return "ok", {"mask_version": MASK_VERSION, "segment": [media.get("start"), media.get("end")], "file": rel(target), "dry_run": True}

    # 截圖題若為圖片直連：下載圖片後遮蔽
    if cat == "still" and not is_youtube(url):
        raw_img = DIRS["raw"] / f"{q['id']}-src"
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "Mozilla/5.0"})
            raw_img.write_bytes(
                urllib.request.urlopen(req, timeout=30).read())
        except Exception as exc:  # noqa: BLE001
            return "failed", {"file": None, "error": f"圖片下載失敗：{exc}"}
        ok, err = run(["ffmpeg", "-y", "-i", str(raw_img),
                       "-vf", mask_filter(regions), "-frames:v", "1",
                       str(target)])
        if ok and reveal and not args.no_reveal:
            run(["ffmpeg", "-y", "-i", str(raw_img), "-frames:v", "1",
                 str(reveal)])
        if not args.keep_raw:
            raw_img.unlink(missing_ok=True)
        return ("ok" if ok else "failed"), \
            {"file": rel(target) if ok else None, "error": err or None,
             "mask_regions": regions}

    raw, ok, err = download_raw(q, ytdlp, dry_run=False)
    if not ok:
        return "failed", {"file": None, "error": err}
    start, end = media.get("start"), media.get("end")
    dur = (end - start) if (start is not None and end is not None) else None
    try:
        if cat == "text":
            seg = lyrics_reveal_segment(q) or (0, 30)
            lo, rdur = seg[0], seg[1] - seg[0]
            ok, err = run(["ffmpeg", "-y", "-ss", "0",
                           "-i", str(raw), "-vn", "-t", str(rdur),
                           "-c:a", "aac", "-b:a", "160k", str(target)])
        elif cat == "audio":
            rs, re_ = media.get("reveal_start"), media.get("reveal_end")
            lo = min(start, rs) if (rs is not None and start is not None) else (start or 0)
            cmd = ["ffmpeg", "-y", "-ss", str((start or 0) - lo), "-i", str(raw), "-vn"]
            if dur:
                cmd += ["-t", str(dur)]
            cmd += [*music_filter(dur),
                    "-c:a", "aac", "-b:a", "160k", str(target)]
            ok, err = run(cmd)
            if ok and reveal and rs is not None and not args.no_reveal:
                rdur = (re_ - rs) if re_ is not None else 30
                run(["ffmpeg", "-y", "-ss", str(rs - lo), "-i", str(raw), "-vn",
                     "-t", str(rdur), "-c:a", "aac", "-b:a", "160k", str(reveal)])
        elif cat == "still":
            # raw 為截圖秒起 3 秒片段，取第 0.5 秒幀（避開切點黑幀）
            ok, err = run(["ffmpeg", "-y", "-ss", "0.5", "-i", str(raw),
                           "-vf", mask_filter(regions), "-frames:v", "1",
                           "-q:v", "3", str(target)])
            if ok and reveal and not args.no_reveal:
                run(["ffmpeg", "-y", "-ss", "0.5", "-i", str(raw),
                     "-frames:v", "1", "-q:v", "3", str(reveal)])
        else:
            cmd = ["ffmpeg", "-y", "-i", str(raw),
                   "-vf", mask_filter(regions)]
            if dur:
                cmd += ["-t", str(dur)]
            cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20"]
            if q["type"] == "music_mv_muted":
                cmd += ["-an"]  # 靜音片段：只裁30秒＋去音軌，畫面原樣不遮蔽
            else:
                cmd += ["-c:a", "aac", "-b:a", "128k"]
            cmd += ["-movflags", "+faststart", str(target)]
            ok, err = run(cmd)
            if ok and reveal and not args.no_reveal:
                cmd2 = ["ffmpeg", "-y", "-i", str(raw)]
                if dur:
                    cmd2 += ["-t", str(dur)]
                cmd2 += ["-c:v", "libx264", "-preset", "veryfast",
                         "-crf", "20", "-c:a", "aac", "-b:a", "128k",
                         "-movflags", "+faststart", str(reveal)]
                run(cmd2)
    finally:
        if not args.keep_raw:
            raw.unlink(missing_ok=True)
    if not ok or not target.exists():
        return "failed", {"file": None, "error": err or "ffmpeg 處理失敗"}
    return "ok", {"mask_version": MASK_VERSION, "segment": [media.get("start"), media.get("end")], "file": rel(target),
                  "reveal_file": rel(reveal) if reveal
                  and reveal.exists() else None,
                  "mask_regions": regions or None,
                  "duration_sec": dur}


def load_questions(args):
    banks = []
    for path in sorted(BANKS_DIR.glob("bank-*.json")):
        doc = json.loads(path.read_text(encoding="utf-8"))
        if args.bank and args.bank != "all" and doc["bank_id"] != args.bank:
            continue
        banks.append(doc)
    if args.bank and args.bank != "all" and not banks:
        sys.exit(f"找不到題庫 {args.bank}（可用 bank-1..bank-24 或 all）")
    only = set(args.only.split(",")) if args.only else None
    types = set(args.type.split(",")) if args.type else None
    if types and not types <= ALL_TYPES:
        sys.exit(f"--type 不合法：{sorted(types - ALL_TYPES)}，"
                 f"可用 {sorted(ALL_TYPES)}")
    out = []
    for doc in banks:
        for q in doc["questions"]:
            if only and q["id"] not in only:
                continue
            if types and q["type"] not in types:
                continue
            if getattr(args, "music_seconds", None) and q["type"] in MUSIC_TYPES:
                m = q.get("media") or {}
                if m.get("start") is not None and m.get("end") is not None:
                    if q["type"] == "music_ending":
                        m["start"] = max(0, m["end"] - args.music_seconds)
                    else:
                        m["end"] = m["start"] + args.music_seconds
            out.append((doc["bank_id"], q))
    return out


def main():
    parser = argparse.ArgumentParser(
        description="下載 YouTube 片段並依題型遮蔽處理到 media/ 分類資料夾")
    parser.add_argument("--bank", default=None,
                        help="bank-1..bank-24 或 all（預設 all）")
    parser.add_argument("--type", help="只處理指定題型，逗號分隔，"
                        "如 drama_clip,drama_meme")
    parser.add_argument("--only", help="只處理指定題目 id，逗號分隔")
    parser.add_argument("--dry-run", action="store_true",
                        help="只列出將下載與處理什麼，不實際執行")
    parser.add_argument("--force", action="store_true",
                        help="重載：先刪除舊檔再重新下載處理")
    parser.add_argument("--keep-raw", action="store_true",
                        help="保留 media/raw/ 原始下載片段")
    parser.add_argument("--no-reveal", action="store_true",
                        help="不產生揭曉用未遮蔽版")
    parser.add_argument("--mask", choices=sorted(MASK_PRESETS),
                        default="default",
                        help="遮蔽預設：default（角+上下帶）/corners/full/none")
    parser.add_argument("--jobs", type=int, default=1,
                        help="同時處理幾題（預設 1；太多可能被 YouTube 限速）")
    parser.add_argument("--music-seconds", type=int, default=None,
                        help="音樂題自訂下載秒數（如 20/30/45），結尾題往前取")
    parser.add_argument("--mask-region", action="append", default=[],
                        metavar="ID:X,Y,W,H",
                        help="為指定題目追加遮蔽區（比例 0~1），可重複")
    args = parser.parse_args()

    overrides = {}
    for spec in args.mask_region:
        m = re.fullmatch(r"([\w-]+):([\d.]+),([\d.]+),([\d.]+),([\d.]+)", spec)
        if not m:
            sys.exit(f"--mask-region 格式錯誤：{spec}（應為 ID:X,Y,W,H）")
        overrides.setdefault(m.group(1), []).append(
            tuple(float(m.group(i)) for i in range(2, 6)))

    for d in DIRS.values():
        d.mkdir(parents=True, exist_ok=True)
    ytdlp = ytdlp_cmd()
    if not args.dry_run:
        if not ytdlp:
            sys.exit("找不到 yt-dlp，請先：python3 -m pip install "
                     "-r requirements.txt")
        if not shutil.which("ffmpeg"):
            sys.exit("找不到 ffmpeg，請安裝：macOS `brew install ffmpeg`、"
                     "Windows `winget install Gyan.FFmpeg`、"
                     "Ubuntu `sudo apt install ffmpeg`")

    questions = load_questions(args)
    manifest_path = MEDIA_DIR / "manifest.json"
    manifest = {}
    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            manifest = {}
    counts = {"ok": 0, "skipped": 0, "failed": 0, "no_url": 0}
    failures = []
    lock = threading.Lock()

    def handle(item):
        bank_id, q = item
        status, detail = process_question(q, args, ytdlp, overrides,
                                          manifest.get(q["id"]))
        with lock:
            counts[status] += 1
            if status == "failed":
                failures.append((q["id"], detail.get("error")))
            if not args.dry_run:
                manifest[q["id"]] = {
                    "bank": bank_id, "type": q["type"], "status": status,
                    "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    **detail}
                manifest_path.write_text(
                    json.dumps(manifest, ensure_ascii=False, indent=2),
                    encoding="utf-8")

    with concurrent.futures.ThreadPoolExecutor(max(1, args.jobs)) as pool:
        list(pool.map(handle, questions))
    print(f"\n完成：成功 {counts['ok']}、已存在跳過 {counts['skipped']}、"
          f"失敗 {counts['failed']}、無連結 {counts['no_url']}"
          f"（共 {len(questions)} 題）")
    print("分類資料夾：media/audio-only（猜歌音訊）、"
          "media/video-masked（片段遮蔽）、media/stills-masked（截圖遮蔽）、"
          "media/reveal（揭曉未遮蔽）"
          + ("、media/raw（原始片段，已保留）" if args.keep_raw else ""))
    if failures:
        print("失敗清單：")
        for qid, err in failures:
            print(f"  {qid}: {err}")
        print("修好網路/連結後重跑同一指令即可續跑（已完成自動跳過）。")
    return 1 if counts["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
