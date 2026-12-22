import argparse, importlib.util, pathlib, unittest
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

if __name__ == "__main__":
    unittest.main()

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
