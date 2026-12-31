"""計分、提示投票、播放流程、改判與離線玩家的測試。"""
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import game_rules  # noqa: E402
import server  # noqa: E402

# 測試要指定第幾題，先關掉隨機順序；隨機本身另有測試
game_rules.SETTINGS["shuffle"] = (False, None, None, "每次開局題目順序隨機")


def sub(title=True, artist=False, hinted=False, ms=30000):
    return {"title_ok": title, "artist_ok": artist, "hinted": hinted,
            "reaction_ms": ms}


class ScoreTest(unittest.TestCase):
    def setUp(self):
        self.settings = game_rules.default_settings()

    def score(self, **subs):
        return game_rules.score_submissions(200, subs, self.settings)

    def test_faster_is_higher_and_minimum_is_question_points(self):
        got = self.score(a=sub(ms=0), b=sub(ms=15000), c=sub(ms=30000),
                         d=sub(ms=40000), e=sub(ms=50000), f=sub(ms=60000))
        self.assertEqual(got, {"a": 350, "b": 290, "c": 230, "d": 220,
                               "e": 210, "f": 200})

    def test_artist_bonus_and_hint(self):
        got = self.score(a=sub(artist=True), b=sub(title=False, artist=True),
                         c=sub(hinted=True, ms=31000), d=sub(title=False))
        self.assertEqual(got, {"a": 350, "b": 100, "c": 140, "d": 0})

    def test_settings_are_validated_and_saved(self):
        with self.assertRaises(ValueError):
            game_rules.clean_settings({"question_seconds": 0})
        with self.assertRaises(ValueError):
            game_rules.clean_settings({"auto_next": 1})
        with self.assertRaises(ValueError):
            game_rules.clean_settings({"nope": 1})
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "settings.local.json"
            game = server.Game(server.load_banks(), settings_path=path)
            game.host_action("update_settings", {"values": {"artist_bonus": 70}})
            self.assertEqual(game_rules.load_settings(path)["artist_bonus"], 70)
            path.write_text("{壞掉", encoding="utf-8")
            self.assertEqual(game_rules.load_settings(path)["artist_bonus"], 100)


class FlowTest(unittest.TestCase):
    """bank-12 第 1 題《告白氣球》—周杰倫，全部用輸入題。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        old = server.MEDIA_DIR
        self.addCleanup(lambda: setattr(server, "MEDIA_DIR", old))
        server.MEDIA_DIR = pathlib.Path(tmp.name)
        for name in ("audio-only", "reveal"):
            (server.MEDIA_DIR / name).mkdir()
        banks = server.load_banks()
        for q in banks["bank-12"]["questions"][:2]:
            q["type"] = "music_chorus"
        self.game = game = server.Game(banks, room_code="FLOW")
        self.timers = []  # 不真的等，記下來由測試決定何時觸發
        game._later = lambda sec, func, *args: self.timers.append((sec, func, args))
        game.host_action("select_bank", {"bank_id": "bank-12"})
        game.host_action("set_answer_mode", {"answer_mode": "input"})
        self.players = [game.join_player("FLOW", n, t) for n, t in
                        (("甲", "team-1"), ("乙", "team-1"), ("丙", "team-2"))]
        for q in game.active_questions()[:2]:
            (server.MEDIA_DIR / "audio-only" / f"{q['id']}.m4a").write_bytes(b"x")
            (server.MEDIA_DIR / "reveal" / f"{q['id']}.mp4").write_bytes(b"x")
        game.host_action("start_game", {})
        self.fire(server.Game._countdown_done)

    def fire(self, func):
        """觸發最近一個指定的計時器，回傳它等幾秒。"""
        item = next(t for t in reversed(self.timers) if t[1].__func__ is func)
        self.timers.remove(item)
        item[1](*item[2])
        return item[0]

    def answer(self, n, text="", **kw):
        return self.game.submit_answer(self.players[n]["token"], text, **kw)

    def ended(self):
        self.game.host_action("media_ended", {"key": self.game.play["key"]})

    def test_replay_once_then_reveal_then_next(self):
        game = self.game
        self.assertEqual((game.play["by"], game.play["limit"]), ("page", 30))
        first = game.play["key"]
        self.answer(0, "告白氣球")
        self.ended()
        self.assertEqual(self.fire(server.Game._replay), 3)
        self.assertNotEqual(game.play["key"], first)
        game.host_action("media_ended", {"key": first})  # 舊的回報不算
        self.assertNotEqual(game.play["key"], game.finished_key)
        self.answer(1, unknown=True)
        self.assertEqual(game.phase, "playing")
        self.answer(2, "稻香")  # 已播滿過，最後一人答完就公布
        self.assertEqual(game.phase, "revealed")
        self.assertEqual((game.play["by"], game.play["limit"]), ("page", 60))
        self.ended()  # 解答播完停著，等主持人按下一題
        self.assertEqual((game.phase, game.q_index), ("revealed", 0))
        game.host_action("next_question", {})
        self.assertEqual((game.phase, game.q_index), ("playing", 1))

    def test_never_reveals_until_everyone_has_answered(self):
        game = self.game
        self.answer(0, "告白氣球")
        self.assertEqual(game.waiting_for(), [])
        self.ended()
        self.fire(server.Game._replay)
        self.ended()
        self.assertEqual(game.phase, "playing")
        self.assertEqual(game.host_state(display=True)["waiting_for"], ["乙", "丙"])
        for action in ("close_answering", "reveal"):
            with self.assertRaises(server.GameError):
                game.host_action(action, {})
        self.answer(1, unknown=True)
        self.assertEqual(game.phase, "playing")
        self.answer(2, unknown=True)
        self.assertEqual(game.phase, "revealed")

    def test_waiting_ends_when_the_last_one_leaves(self):
        self.answer(0, "告白氣球")
        self.answer(1, unknown=True)
        self.ended()
        self.fire(server.Game._replay)
        self.ended()
        self.game.leave_player(self.players[2]["token"])
        self.assertEqual(self.game.phase, "revealed")

    def test_team_score_is_the_sum_of_its_members(self):
        game = self.game
        for n in range(3):
            self.answer(n, "告白氣球")
        self.ended()
        red = [game.player_scores[p["id"]] for p in self.players[:2]]
        self.assertEqual(game.scores["team-1"], sum(red))
        self.assertGreater(game.scores["team-1"], game.scores["team-2"])

    def test_each_game_shuffles_the_questions(self):
        game = self.game
        plain = [q["id"] for q in game.active_questions()]
        rounds = [q["round"] for q in game.active_questions()]
        game.host_action("update_settings", {"values": {"shuffle": True}})
        seen = set()
        for _ in range(3):
            game.host_action("start_game", {})
            order = game.active_questions()
            self.assertEqual(sorted(q["id"] for q in order), sorted(plain))
            self.assertEqual([q["round"] for q in order], rounds)
            seen.add(tuple(q["id"] for q in order))
            # 選項避開這一局已經公布過的答案，不是檔案順序
            shown = {q["answer"] for q in order[:5]}
            self.assertFalse(shown & set(game.question_options(order[5])))
        self.assertEqual(len(seen), 3)

    def test_player_who_disconnects_after_answering_still_scores(self):
        game, pid = self.game, self.players[0]["id"]
        conn = game.subscribe("player", self.players[0]["token"])
        self.answer(0, "告白氣球")
        game.unsubscribe(conn)
        self.fire(server.Game._drop_if_gone)
        self.assertNotIn(pid, game.players)
        self.answer(1, unknown=True)
        self.answer(2, unknown=True)
        self.ended()
        self.assertGreater(game.player_scores[pid], 100)
        self.assertEqual(game.scores["team-1"],
                         game.player_scores[pid])
        game.host_action("mark_answer", {"player_id": pid, "field": "title_ok",
                                         "value": False})
        self.assertEqual(game.player_scores[pid], 0)

    def test_closing_one_of_two_tabs_keeps_the_player(self):
        game, token = self.game, self.players[0]["token"]
        game.subscribe("player", token, tab="old")
        kept = game.subscribe("player", token, tab="new")
        game.leave_player(token, soft=True, tab="old")
        self.fire(server.Game._drop_if_gone)
        self.assertEqual(len(game.players), 3)
        self.assertIn(kept, [s[0] for s in game.subscribers])

    def test_late_next_click_does_not_skip_the_new_question(self):
        game = self.game
        seq = game.load_seq
        game.host_action("next_question", {"load_seq": seq})
        game.host_action("next_question", {"load_seq": seq})
        self.assertEqual(game.q_index, 1)

    def test_show_submissions_still_settles_when_media_ends(self):
        self.game.host_action("update_settings", {"values": {"play_full": True}})
        for n in range(3):
            self.answer(n, unknown=n > 0, text="告白氣球" if n == 0 else "")
        self.game.host_action("show_submissions", {})
        self.ended()
        self.assertEqual(self.game.phase, "revealed")

    def test_reopening_does_not_reset_the_clock(self):
        opened = self.game.open_at
        self.game.host_action("open_answering", {})
        self.assertEqual(self.game.open_at, opened)

    def test_reveals_as_soon_as_everyone_has_answered(self):
        self.answer(0, "告白氣球")
        self.answer(1, unknown=True)
        self.assertEqual(self.game.phase, "playing")
        question_play = self.game.play["key"]
        self.answer(2, "稻香")
        self.assertEqual(self.game.phase, "revealed")
        self.assertEqual(self.game.play["limit"], 60)
        # 題目晚到的播完回報不能把解答當成播完
        self.game.host_action("media_ended", {"key": question_play})
        self.assertIsNone(self.game.finished_key)

    def test_everyone_answered_waits_when_play_full_is_on(self):
        self.game.host_action("update_settings", {"values": {"play_full": True}})
        for n in range(3):
            self.answer(n, "告白氣球")
        self.assertEqual(self.game.phase, "playing")
        self.ended()
        self.assertEqual(self.game.phase, "revealed")

    def test_auto_next_can_be_turned_on(self):
        self.game.host_action("update_settings", {"values": {"auto_next": True}})
        self.game.host_action("reveal", {"force": True})
        self.ended()
        self.assertEqual((self.game.phase, self.game.q_index), ("playing", 1))

    def test_live_answers_only_on_host_and_regrade_before_and_after(self):
        game = self.game
        self.answer(0, "表白球 周董")
        host = game.host_state()
        self.assertEqual(host["submissions"], [])
        self.assertEqual(host["answers"][0]["answer"], "表白球 周董")
        self.assertTrue(host["answers"][0]["artist_ok"])
        self.assertFalse(host["answers"][0]["title_ok"])
        self.assertNotIn("表白球", str(game.host_state(display=True)))
        phone = game.player_state(self.players[1]["token"])
        self.assertNotIn("answers", phone)
        self.assertNotIn("表白球", str(phone))
        mark = {"player_id": self.players[0]["id"], "field": "title_ok"}
        game.host_action("mark_answer", {**mark, "value": True})
        self.answer(1, unknown=True)
        self.answer(2, unknown=True)
        self.ended()
        pid = self.players[0]["id"]
        full = game.player_scores[pid]
        self.assertGreater(full, 200)
        self.assertEqual(game.scores["team-1"], full)
        self.assertEqual(game.player_stats[pid]["correct"], 1)
        # 公布後改判：補差額，中間手動加的分數保留
        game.host_action("adjust_score", {"entity_id": "team-1",
                                          "player_id": pid, "delta": 30})
        game.host_action("mark_answer", {**mark, "value": False})
        self.assertEqual(game.player_scores[pid], 130)
        self.assertEqual(game.scores["team-1"], 130)
        self.assertEqual(game.player_stats[pid]["correct"], 0)
        with self.assertRaises(server.GameError):
            game.host_action("mark_answer", {**mark, "value": "yes"})

    def test_history_keeps_previous_questions(self):
        self.answer(0, "告白氣球")
        self.game.host_action("close_answering", {"force": True})
        self.game.host_action("next_question", {})
        self.assertEqual(len(self.game.records), 1)
        record = self.game.records[0]
        self.assertEqual(record["answer"], "《告白氣球》—周杰倫")
        self.assertEqual([r["answered"] for r in record["rows"]],
                         [True, False, False])
        self.assertGreater(record["rows"][0]["points"], 0)

    def test_hint_vote_majority_and_after_hint_score(self):
        game = self.game
        self.answer(0, "告白氣球")
        votes = [p["token"] for p in self.players]
        with self.assertRaises(server.GameError):
            game.vote_hint(votes[0])  # 答過的人不能投
        game.vote_hint(votes[1])
        self.assertEqual(game.hint_tally(), (1, 2))
        self.assertFalse(game.hint_shown)
        game.vote_hint(votes[1], False)
        game.vote_hint(votes[1])
        game.vote_hint(votes[2])
        self.assertTrue(game.hint_shown)
        self.assertNotIn(game.question["hint"],
                         str(game.player_state(votes[1])))
        self.answer(1, "告白氣球")
        self.assertFalse(game.submissions[self.players[0]["id"]]["hinted"])
        self.assertTrue(game.submissions[self.players[1]["id"]]["hinted"])

    def test_leaving_players_are_removed_and_can_return(self):
        game = self.game
        token = self.players[2]["token"]
        conn = game.subscribe("player", token)
        self.answer(0, "告白氣球")
        self.answer(1, "告白氣球")
        self.ended()
        self.assertEqual(game.phase, "playing")
        game.unsubscribe(conn)
        self.assertEqual(self.fire(server.Game._drop_if_gone), 60)
        self.assertEqual(game.phase, "revealed")  # 不再等離開的人
        self.assertEqual(len(game.host_state()["players"]), 2)
        self.assertIsNone(game.player_state(token)["me"])
        game.subscribe("player", token)
        self.assertEqual(game.player_state(token)["me"]["nickname"], "丙")
        # 重新整理：幾秒內連回來就不會被移除
        game.leave_player(token, soft=True)
        game.subscribe("player", token)
        self.fire(server.Game._drop_if_gone)
        self.assertEqual(len(game.players), 3)
        game.leave_player(token)
        self.assertEqual(len(game.players), 2)

    def test_text_question_is_timed_by_server(self):
        game = self.game
        game.host_action("update_settings", {"values": {"play_full": True}})
        game.active_questions()[1]["type"] = "music_emoji"
        game.host_action("next_question", {})
        self.fire(server.Game._countdown_done)
        self.assertEqual(game.play["by"], "server")
        for n in range(3):
            self.answer(n, unknown=True)
        self.assertEqual(game.phase, "playing")
        self.assertEqual(self.fire(server.Game._play_finished), 30)
        self.assertEqual(game.phase, "revealed")

    def test_text_question_gets_one_more_round_then_waits(self):
        game = self.game
        game.active_questions()[1]["type"] = "music_emoji"
        game.host_action("next_question", {})
        self.fire(server.Game._countdown_done)
        self.fire(server.Game._play_finished)
        self.assertEqual(game.phase, "playing")
        self.fire(server.Game._replay)
        self.fire(server.Game._play_finished)
        self.assertEqual(game.phase, "playing")
        self.assertEqual(game.waiting_for(), ["甲", "乙", "丙"])

    def test_typing_dont_know_counts_as_unknown(self):
        self.answer(0, "我不知道")
        self.assertTrue(
            self.game.submissions[self.players[0]["id"]]["unknown"])


if __name__ == "__main__":
    unittest.main()
