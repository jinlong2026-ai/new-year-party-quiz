"""輸入題判定與歌詞遮歌名的測試。"""
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from quiz_text import grade, hide_title  # noqa: E402


class GradeTest(unittest.TestCase):
    def check(self, text, answer, expected, accepted=(), **kw):
        self.assertEqual(grade(text, answer, accepted, **kw), expected, text)

    def test_title_and_artist(self):
        answer = "《告白氣球》—周杰倫"
        for text, expected in {
            "告白氣球": (True, False), "周杰倫 告白氣球": (True, True),
            "告白氣球周杰倫": (True, True), "告白氣球/Jay Chou": (True, True),
            "周董 告白氣球": (True, True), "周傑倫": (False, True),
            "周杰倫": (False, True), "jay": (False, True),
            "稻香": (False, False), "": (False, False), "，": (False, False),
        }.items():
            self.check(text, answer, expected)

    def test_sixty_percent_is_enough(self):
        self.check("告白汽球", "《告白氣球》—周杰倫", (True, False))
        self.check("小幸福", "《小幸運》—田馥甄", (True, False))
        self.check("晴地", "《晴天》—周杰倫", (False, False))
        self.check("告白", "《告白氣球》—周杰倫", (False, False))
        self.check("shape you", "《Shape of You》—Ed Sheeran", (True, False))
        self.check("告白汽球", "《告白氣球》—周杰倫", (False, False), ratio=0.9)

    def test_other_known_title_is_wrong(self):
        self.check("想念你", "《想見你》—八三夭", (False, False),
                   other_titles={"想念你"})

    def test_original_singer_also_counts(self):
        for name in ("張惠妹", "那英"):
            self.check(f"默 {name}", "《默》—張惠妹", (True, True),
                       also_artists=["那英"])
        self.check("默 那英", "《默》—張惠妹", (True, False))

    def test_listing_many_titles_is_wrong(self):
        self.check("晴天 稻香 告白氣球", "《告白氣球》—周杰倫", (False, False),
                   other_titles={"晴天", "稻香"})
        self.check("想見你 想見你 想見你", "《想見你想見你想見你》—八三夭",
                   (True, False), other_titles={"想見你"})

    def test_either_language_counts(self):
        self.check("blue bird", "《ブルーバード (Blue Bird)》—いきものがかり", (True, False))
        self.check("戀愛", "《戀愛ING》—五月天", (True, False))
        self.check("利比", "《小城夏天》—LBI利比", (False, True))
        self.check("mayday 戀愛ing", "《戀愛ING》—五月天", (True, True))
        self.check("咒術迴戰", "《廻廻奇譚》—Eve（咒術迴戰 OP）", (False, False))

    def test_artist_in_accepted_answer_is_not_title(self):
        self.check("鄧紫棋", "《泡沫》—鄧紫棋", (False, True),
                   accepted=["泡沫", "鄧紫棋 泡沫"])

    def test_drama(self):
        self.check("命中注定我愛妳", "《命中注定我愛你》", (True, False))
        self.check("流星花園", "《命中注定我愛你》", (False, False))


class HideTitleTest(unittest.TestCase):
    def test_hides_full_partial_and_repeated_titles(self):
        self.assertEqual(hide_title("我要的小幸運", "小幸運"), "我要的○○○")
        self.assertNotIn("想見你", hide_title("只想見你", "想見你想見你想見你"))
        self.assertNotIn("戀愛", hide_title("戀愛 ing", "戀愛ING"))
        self.assertNotIn("Blue", hide_title("a Blue Bird", "ブルーバード (Blue Bird)"))
        self.assertNotIn("幸運", hide_title("最幸運的事", "小幸運"))

    def test_leaves_other_words(self):
        self.assertEqual(hide_title("dynamite", "Dynamit"), "dynamite")
        self.assertEqual(hide_title("今天天氣很好", "晴天"), "今天天氣很好")


if __name__ == "__main__":
    unittest.main()
