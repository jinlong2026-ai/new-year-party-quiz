import argparse, importlib.util, io, json, pathlib, tempfile, unittest
from unittest import mock
ROOT = pathlib.Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("dm", ROOT/"scripts/download_media.py")
dm = importlib.util.module_from_spec(spec); spec.loader.exec_module(dm)

class MaskTest(unittest.TestCase):
    def test_bottom_not_masked(self):
        for preset in dm.MASK_PRESETS:
            regs = dm.mask_regions({"id":"x","notes":"左下 logo 下三分之一"}, preset, {})
            self.assertFalse([r for r in regs if r[1] > 0.5 and r[3] < 0.9], preset)

class DefaultMaskCoverageTest(unittest.TestCase):
    def test_default_covers_top_corners_and_band(self):
        regs = dm.mask_regions({"id":"x","notes":"左上劇名logo與右上台標須遮蔽"}, "default", {})
        def covered(x,y): return any(rx<=x<rx+rw and ry<=y<ry+rh for rx,ry,rw,rh in regs)
        for x,y in [(0.02,0.02),(0.22,0.12),(0.78,0.12),(0.98,0.02),(0.5,0.06)]:
            self.assertTrue(covered(x,y),(x,y,regs))
        self.assertFalse(covered(0.5,0.85))  # 下方字幕不遮
        self.assertLessEqual(dm.mask_area(regs),0.12)  # 預設約10%，不要遮太多
    def test_notes_side_strips(self):
        regs = dm.mask_regions({"id":"x","notes":"裁左右模糊邊；右側下集預告直式字須遮蔽"}, "default", {})
        self.assertTrue(any(r[0]==0 and r[3]==1.0 for r in regs))
        self.assertTrue(any(r[0]>=0.94 and r[3]==1.0 for r in regs))
        self.assertLessEqual(dm.mask_area(regs),0.20)

class ForceReloadTest(unittest.TestCase):
    def test_force_deletes_old_files_before_download(self):
        q = {"id":"test-q99","type":"drama_clip",
             "media":{"url":"https://www.youtube.com/watch?v=invalid","start":0,"end":5}}
        for d in dm.DIRS.values(): d.mkdir(parents=True, exist_ok=True)
        old = [dm.target_path(q), dm.reveal_path(q), dm.DIRS["raw"]/"test-q99.mp4.part"]
        for f in old: f.write_bytes(b"old")
        args = argparse.Namespace(force=True, dry_run=False, no_reveal=False,
                                  mask="default", keep_raw=False)
        status, _ = dm.process_question(q, args, ["false"], {})
        self.assertEqual(status, "failed")  # 下載失敗
        for f in old: self.assertFalse(f.exists(), f)  # 舊檔已先刪除

class TypeChangeTest(unittest.TestCase):
    def test_old_type_file_removed(self):
        with tempfile.TemporaryDirectory(dir=dm.ROOT) as tmp:
            dirs = {k: pathlib.Path(tmp) / k for k in dm.DIRS}
            for d in dirs.values(): d.mkdir()
            with mock.patch.dict(dm.DIRS, dirs):
                old = dirs["audio"] / "test-q98.m4a"
                other = dirs["audio"] / "test-q981.m4a"
                old.touch(); other.touch()
                dm.delete_existing({"id": "test-q98", "type": "music_mv_muted"})
                self.assertFalse(old.exists())
                self.assertTrue(other.exists())

class MaskAreaCapTest(unittest.TestCase):
    def test_mask_never_exceeds_20_percent(self):
        for preset in dm.MASK_PRESETS:
            for notes in ("", "遮中右 左右邊欄 上方劇名大字"):
                regs = dm.mask_regions({"id":"x","notes":notes}, preset, {})
                self.assertLessEqual(dm.mask_area(regs), 0.20, (preset, notes, regs))

class Bank8DownloadTest(unittest.TestCase):
    def test_mv_muted_no_mask_video_category(self):
        q = {"id": "b8-q18", "type": "music_mv_muted",
             "notes": "上方劇名logo 左右邊欄", "media": {}}
        self.assertEqual(dm.category(q["type"]), "video")
        self.assertEqual(dm.mask_regions(q, "full", {"b8-q18": [(0, 0, .5, .5)]}), [])
        self.assertTrue(str(dm.target_path(q)).endswith("video-masked/b8-q18.mp4"))
        self.assertTrue(str(dm.reveal_path(q)).endswith("reveal/b8-q18.mp4"))

    def test_lyrics_text_only_reveal_audio(self):
        q = {"id": "b8-q49", "type": "music_lyrics_text", "media": {}}
        self.assertEqual(dm.category(q["type"]), "text")
        self.assertTrue(str(dm.target_path(q)).endswith("reveal/b8-q49.m4a"))
        self.assertEqual(dm.target_path(q), dm.reveal_path(q))
        q["media"] = {"reveal_start": 82, "reveal_end": 102}
        self.assertEqual(dm.lyrics_reveal_segment(q), (80, 104))

class ThemedBankDownloadTest(unittest.TestCase):
    def question(self, kind, **extra):
        return {"id": "b9-q01", "type": kind, "answer": "《測試歌》—某人",
                "media": {"url": "https://www.youtube.com/watch?v=x", "start": 5,
                          "end": 35, "reveal_start": 60, "reveal_end": 90,
                          "reveal_video": True}, **extra}

    def test_parse_lrc(self):
        self.assertEqual(dm.parse_lrc("[ti:x]\n[00:01.50]甲\n[01:02.00] 乙\n[01:05.00]"),
                         [(1.5, "甲"), (62.0, "乙")])

    def test_hide_title_ignores_case_spacing_and_variants(self):
        self.assertEqual(dm.hide_title("say honey, now", "Honey"), "say ○○○○○, now")
        self.assertEqual(dm.hide_title("唱 測試 歌 吧", "測試歌"), "唱 ○○○ 吧")
        self.assertEqual(dm.hide_title("只有妳好", "你好"), "只有○○")

    def test_lyrics_are_traditional_masked_and_converted(self):
        payload = {"syncedLyrics": "[00:10.00]测试歌 你好\n[00:20.00]不要這行"}
        q = self.question("music_lyrics_zhuyin",
                          lyrics_ref={"id": 1, "from": 10.0, "to": 12.0})
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(dm.DIRS, {"lyrics": pathlib.Path(tmp)}), \
                mock.patch.object(dm.urllib.request, "urlopen",
                                  return_value=io.BytesIO(json.dumps(payload).encode())):
            dm.fetch_lyrics(q)
            data = json.loads(dm.lyrics_path(q).read_text(encoding="utf-8"))
        self.assertEqual(data["original"], ["測試歌 你好"])
        self.assertEqual(data["lines"], ["○○○ 你好"])
        self.assertIn("ㄋㄧˇ ㄏㄠˇ", data["zhuyin"][0])

    def test_reveal_is_thirty_second_video_with_sound(self):
        q = self.question("music_emoji")
        commands = []
        with tempfile.TemporaryDirectory(dir=dm.ROOT) as tmp:
            root = pathlib.Path(tmp)
            dirs = {k: root / k for k in dm.DIRS}
            for d in dirs.values():
                d.mkdir()

            def fake_run(cmd, *a, **k):
                commands.append(cmd)
                pathlib.Path(cmd[-1]).write_bytes(b"x")
                return True, None
            raw = dirs["raw"] / "r.mp4"
            raw.write_bytes(b"x")
            args = argparse.Namespace(force=False, dry_run=False,
                                      no_reveal=False, keep_raw=False)
            with mock.patch.dict(dm.DIRS, dirs), \
                    mock.patch.object(dm, "run", fake_run), \
                    mock.patch.object(dm, "download_raw",
                                      return_value=(raw, True, None)) as fetch:
                status, detail = dm.process_question(q, args, "yt-dlp", {})
                again, _ = dm.process_question(q, args, "yt-dlp", {}, detail)
        self.assertEqual((status, again), ("ok", "skipped"))
        part = fetch.call_args.args[0]["media"]
        self.assertEqual((part["start"], part["end"]), (60, 90))
        self.assertEqual(commands[0][commands[0].index("-t") + 1], "30")
        self.assertNotIn("-an", commands[0])
        self.assertTrue(detail["reveal_file"].endswith("b9-q01.mp4"))


if __name__ == "__main__":
    unittest.main()
