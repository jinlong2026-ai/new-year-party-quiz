#!/usr/bin/env python3
"""把題庫已驗證的媒體片段下載到本機 media/ 快取（主持人自己電腦執行）。

用途：活動現場網路不穩時，server.py 會優先播放 media/ 內的本機片段，
沒有快取才用 YouTube 連結。下載的版權影音/截圖只供活動現場使用，
media/ 已列入 .gitignore，**不要 commit 進公開 repo**。

需求：yt-dlp 與 ffmpeg（pip install yt-dlp；ffmpeg 請用系統套件管理安裝）。

用法：
    python3 scripts/download_media.py              # 下載全部題庫已驗證片段
    python3 scripts/download_media.py --bank bank-1
    python3 scripts/download_media.py --only b1-q05,b1-q07
    python3 scripts/download_media.py --dry-run    # 只列出將下載什麼
    python3 scripts/download_media.py --force      # 已存在也重下

快取檔名 {question_id}.mp4/.m4a/.jpg，內容為依 media.start/end 剪好的片段
（猜歌只下音訊、台劇片段下影片、畫面題下截圖幀或圖片），播放從 0 秒起算。
"""
import argparse
import json
import pathlib
import shutil
import subprocess
import sys
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
BANKS_DIR = ROOT / "data" / "banks"
MEDIA_DIR = ROOT / "media"
MUSIC_TYPES = {"music_intro", "music_lyrics", "music_bridge",
               "music_ending", "drama_theme_song"}


def is_youtube(url):
    return bool(url) and ("youtube.com/" in url or "youtu.be/" in url)


def cache_path(question):
    ext = ".m4a" if question["type"] in MUSIC_TYPES else \
        ".jpg" if question["type"] == "drama_still" else ".mp4"
    return MEDIA_DIR / f"{question['id']}{ext}"


def run(cmd, dry_run):
    print("  $", " ".join(cmd))
    if dry_run:
        return True
    return subprocess.run(cmd).returncode == 0


def download_question(q, dry_run, force):
    media = q["media"]
    url = media.get("url")
    if not url:
        print(f"{q['id']}: 無媒體連結，跳過")
        return "skipped"
    target = cache_path(q)
    if target.exists() and not force:
        print(f"{q['id']}: 快取已存在 {target.name}，跳過（--force 重下）")
        return "skipped"
    start, end = media.get("start"), media.get("end")
    print(f"{q['id']} {q['type']} {q['answer']} -> {target.name}")
    if q["type"] == "drama_still" and not is_youtube(url):
        # 圖片直連：直接下載圖片檔
        if dry_run:
            print(f"  下載圖片 {url}")
            return "ok"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            target.write_bytes(urllib.request.urlopen(req, timeout=30).read())
            return "ok"
        except Exception as exc:  # noqa: BLE001
            print(f"  圖片下載失敗：{exc}")
            return "failed"
    if not shutil.which("yt-dlp"):
        print("  找不到 yt-dlp，請先 pip install yt-dlp")
        return "failed"
    section = []
    if start is not None and end is not None:
        section = ["--download-sections", f"*{start}-{end}",
                   "--force-keyframes-at-cuts"]
    elif start is not None:
        section = ["--download-sections", f"*{start}-inf",
                   "--force-keyframes-at-cuts"]
    if q["type"] in MUSIC_TYPES:
        # 猜歌只下音訊（主持人頁遮罩播放，不露畫面）
        cmd = ["yt-dlp", "-x", "--audio-format", "m4a", *section,
               "-o", str(target.with_suffix(".%(ext)s")), url]
        ok = run(cmd, dry_run)
        # yt-dlp 可能產出 .m4a 以外副檔名，統一改名
        if ok and not dry_run and not target.exists():
            for cand in MEDIA_DIR.glob(f"{q['id']}.*"):
                cand.rename(target)
                break
        return "ok" if ok else "failed"
    if q["type"] == "drama_still":
        # 官方影片截圖幀：先下該秒附近片段，再用 ffmpeg 抽一幀
        tmp = MEDIA_DIR / f"{q['id']}-frame.mp4"
        at = start or 0
        cmd = ["yt-dlp", "-f", "mp4/best",
               "--download-sections", f"*{at}-{at + 2}",
               "--force-keyframes-at-cuts", "-o", str(tmp), url]
        if not run(cmd, dry_run):
            return "failed"
        if dry_run:
            return "ok"
        if not shutil.which("ffmpeg"):
            print("  找不到 ffmpeg，無法抽截圖幀")
            return "failed"
        ok = run(["ffmpeg", "-y", "-i", str(tmp), "-frames:v", "1",
                  str(target)], dry_run)
        tmp.unlink(missing_ok=True)
        return "ok" if ok else "failed"
    cmd = ["yt-dlp", "-f", "mp4/best", *section, "-o", str(target), url]
    return "ok" if run(cmd, dry_run) else "failed"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bank", help="只下載某套題庫，如 bank-1")
    parser.add_argument("--only", help="只下載指定題目 id，逗號分隔")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    MEDIA_DIR.mkdir(exist_ok=True)
    only = set(args.only.split(",")) if args.only else None
    counts = {"ok": 0, "skipped": 0, "failed": 0}
    for path in sorted(BANKS_DIR.glob("bank-*.json")):
        doc = json.loads(path.read_text(encoding="utf-8"))
        if args.bank and doc["bank_id"] != args.bank:
            continue
        for q in doc["questions"]:
            if only and q["id"] not in only:
                continue
            counts[download_question(q, args.dry_run, args.force)] += 1
    print(f"\n完成：成功 {counts['ok']}、跳過 {counts['skipped']}、"
          f"失敗 {counts['failed']}（快取在 {MEDIA_DIR}，勿 commit）")
    return 1 if counts["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
