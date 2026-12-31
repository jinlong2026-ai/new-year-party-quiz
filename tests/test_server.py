#!/usr/bin/env python3
"""本機 Wi-Fi 搶答伺服器自動化測試（標準函式庫 unittest，零依賴）。

執行：python3 -m unittest discover -s tests -v
模擬主持人 + 多名玩家完整流程，並驗證 QR code 內容與玩家 payload 不含答案。
"""
import json
import pathlib
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import game_rules  # noqa: E402
import server  # noqa: E402

# 測試要指定第幾題，先關掉隨機順序；隨機本身另有測試
game_rules.SETTINGS["shuffle"] = (False, None, None, "每次開局題目順序隨機")

HOST_TOKEN = "test-host-token"
ROOM = "TEST"


def qr_decode_text(modules):
    """反解碼本專案產生的 QR 矩陣（byte mode、EC M、mask 0），驗證內容與 RS。"""
    size = len(modules)
    version = (size - 17) // 4
    # 讀 format information 驗證 mask 與 EC level
    fbits = 0
    positions = ([(8, i) for i in range(6)] + [(8, 7), (8, 8), (7, 8)]
                 + [(14 - i, 8) for i in range(9, 15)])
    for i, (x, y) in enumerate(positions):
        if modules[y][x]:
            fbits |= 1 << i
    assert fbits == server._qr_format_bits(0), "format bits 不符"
    # 重建 function module 遮罩
    is_func = [[False] * size for _ in range(size)]

    def mark(x, y):
        if 0 <= x < size and 0 <= y < size:
            is_func[y][x] = True

    for i in range(size):
        mark(6, i)
        mark(i, 6)
    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                mark(cx + dx, cy + dy)
    for cy in server._QR_ALIGN[version]:
        for cx in server._QR_ALIGN[version]:
            if is_func[cy][cx]:
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    mark(cx + dx, cy + dy)
    for x, y in positions:
        mark(x, y)
    for i in range(8):
        mark(size - 1 - i, 8)
    for i in range(8, 15):
        mark(8, size - 15 + i)
    mark(8, size - 8)
    if version >= 7:
        for i in range(18):
            mark(size - 11 + i % 3, i // 3)
            mark(i // 3, size - 11 + i % 3)
    # zigzag 取位元並解除 mask 0
    bits = []
    upward, col = True, size - 1
    while col >= 1:
        if col == 6:
            col = 5
        rows = range(size - 1, -1, -1) if upward else range(size)
        for row in rows:
            for c in (col, col - 1):
                if not is_func[row][c]:
                    bit = 1 if modules[row][c] else 0
                    if (row + c) % 2 == 0:
                        bit ^= 1
                    bits.append(bit)
        upward = not upward
        col -= 2
    ec_len, groups = server._QR_EC_M[version]
    total_cw = sum(n * (d + ec_len) for n, d in groups)
    codewords = []
    for i in range(total_cw):
        byte = 0
        for bit in bits[i * 8:(i + 1) * 8]:
            byte = (byte << 1) | bit
        codewords.append(byte)
    # 反交錯還原區塊，逐塊驗證 RS 校驗碼
    blocks = []
    sizes = [d for count, d in groups for _ in range(count)]
    data_part, ec_part = codewords[:sum(sizes)], codewords[sum(sizes):]
    idx = 0
    block_data = [[] for _ in sizes]
    for i in range(max(sizes)):
        for b, size_b in enumerate(sizes):
            if i < size_b:
                block_data[b].append(data_part[idx])
                idx += 1
    block_ec = [[] for _ in sizes]
    idx = 0
    for _ in range(ec_len):
        for b in range(len(sizes)):
            block_ec[b].append(ec_part[idx])
            idx += 1
    for data_b, ec_b in zip(block_data, block_ec):
        assert server._rs_ec(data_b, ec_len) == ec_b, "RS 校驗碼不符"
        blocks.extend(data_b)
    # 解析 bitstream
    stream = []
    for byte in blocks:
        for i in range(7, -1, -1):
            stream.append((byte >> i) & 1)

    def take(n):
        nonlocal stream
        value = 0
        for bit in stream[:n]:
            value = (value << 1) | bit
        stream = stream[n:]
        return value

    assert take(4) == 0b0100, "不是 byte mode"
    length = take(16 if version >= 10 else 8)
    return bytes(take(8) for _ in range(length)).decode("utf-8")


class QrTest(unittest.TestCase):
    def test_format_and_version_bits_known_values(self):
        self.assertEqual(server._qr_format_bits(0), 0x5412)   # EC M, mask 0
        self.assertEqual(server._qr_version_bits(7), 0x07C94)

    def test_join_url_roundtrip(self):
        for url in ("http://192.168.1.10:8765/join?room=AB12",
                    "http://10.0.0.5:8765/join?room=XYZ9",
                    "http://172.20.10.1:8765/join?room=Q7Q7",
                    "http://192.168.100.200:8765/join?room=TEST"):
            self.assertEqual(qr_decode_text(server.qr_matrix(url)), url)

    def test_long_url_higher_version(self):
        url = "http://192.168.1.10:8765/join?room=AB12&extra=" + "x" * 120
        self.assertEqual(qr_decode_text(server.qr_matrix(url)), url)


class ServerFlowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = server.make_server(bind="127.0.0.1", port=0,
                                       host_token=HOST_TOKEN, room_code=ROOM)
        cls.port = cls.httpd.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def call(self, method, path, body=None, expect_error=False):
        req = urllib.request.Request(
            self.base + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            payload = json.loads(exc.read().decode())
            if expect_error:
                return exc.code, payload
            raise AssertionError(f"{method} {path} -> {exc.code}: {payload}")

    def host(self, action, **extra):
        status, data = self.call("POST", "/api/host/action",
                                 {"token": HOST_TOKEN, "action": action, **extra})
        self.assertTrue(data["ok"], data)
        return data

    def join(self, nickname, team_id):
        status, data = self.call("POST", "/api/player/join",
                                 {"room_code": ROOM, "nickname": nickname,
                                  "team_id": team_id})
        self.assertTrue(data["ok"], data)
        return data["player_token"]

    def test_full_flow(self):
        # 大廳：QR 內容網址與房間碼一致、IP 可切換
        status, data = self.call("GET", f"/api/join-url?token={HOST_TOKEN}")
        self.assertIn(f"room={ROOM}", data["join_url"])
        self.assertIn("/join?", data["join_url"])
        self.host("set_join_ip", ip="192.168.1.10")
        status, data = self.call("GET", f"/api/join-url?token={HOST_TOKEN}")
        self.assertEqual(data["join_url"],
                         f"http://192.168.1.10:{self.port}/join?room={ROOM}")
        self.assertEqual(qr_decode_text(server.qr_matrix(data["join_url"])),
                         data["join_url"])
        with urllib.request.urlopen(
                f"{self.base}/api/qr.svg?token={HOST_TOKEN}", timeout=5) as resp:
            svg = resp.read().decode()
        self.assertIn("<svg", svg)
        # 無 host token 不能拿 QR / 操作
        status, _ = self.call("GET", "/api/qr.svg", expect_error=True)
        self.assertEqual(status, 401)
        status, _ = self.call("POST", "/api/host/action",
                              {"action": "start_game"}, expect_error=True)
        self.assertEqual(status, 401)

        # 玩家加入（掃 QR 後只需暱稱選隊）與錯誤房間碼拒絕
        status, _ = self.call("POST", "/api/player/join",
                              {"room_code": "NOPE", "nickname": "x",
                               "team_id": "team-1"}, expect_error=True)
        self.assertEqual(status, 403)
        alice = self.join("小明", "team-1")
        bob = self.join("小華", "team-2")
        carol = self.join("小美", "team-2")

        # 選題庫、開始
        self.host("select_bank", bank_id="bank-1")
        state = self.host("start_game")["state"]
        question = state["host_question"]
        self.assertEqual(state["phase"], "playing")
        self.assertEqual(state["buzz_state"], "closed")

        # 玩家 payload 不含答案／提示／媒體 URL
        status, data = self.call("GET", f"/api/state?role=player&token={alice}")
        raw = json.dumps(data, ensure_ascii=False)
        self.assertNotIn(question["answer"], raw)
        for accepted in question["acceptable_answers"]:
            self.assertNotIn(accepted, raw)
        self.assertNotIn(question["hint"], raw)
        self.assertIsNone(data["state"]["revealed_answer"])
        self.assertEqual(data["state"]["me"]["nickname"], "小明")

        # 未開放搶答要拒絕
        status, _ = self.call("POST", "/api/player/buzz",
                              {"player_token": alice}, expect_error=True)
        self.assertEqual(status, 409)

        # 開放後兩人同時搶，只有一個成功
        self.host("open_buzz")
        results = {}
        barrier = threading.Barrier(2)

        def buzz(name, token):
            barrier.wait()
            results[name] = self.call("POST", "/api/player/buzz",
                                      {"player_token": token},
                                      expect_error=True)

        threads = [threading.Thread(target=buzz, args=("alice", alice)),
                   threading.Thread(target=buzz, args=("bob", bob))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        codes = sorted(code for code, _ in results.values())
        self.assertEqual(codes, [200, 409], results)
        winner_name = "alice" if results["alice"][0] == 200 else "bob"
        loser_token = bob if winner_name == "alice" else alice
        winner_team = "team-1" if winner_name == "alice" else "team-2"

        # 玩家不能判定／改分
        status, _ = self.call("POST", "/api/host/action",
                              {"token": alice, "action": "judge_correct"},
                              expect_error=True)
        self.assertEqual(status, 401)

        # 答錯：扣一半、該隊鎖定、其餘重新開放
        points = question["award_value"]
        state = self.host("judge_wrong")["state"]
        self.assertEqual(state["buzz_state"], "open")
        self.assertIn(winner_team, state["locked_entities"])
        board = {r["entity_id"]: r["score"] for r in state["leaderboard"]}
        self.assertEqual(board[winner_team], -(points // 2))
        # 被鎖定隊伍（含同隊另一人）不能再搶
        locked_token = alice if winner_name == "alice" else carol
        status, _ = self.call("POST", "/api/player/buzz",
                              {"player_token": locked_token}, expect_error=True)
        self.assertEqual(status, 409)

        # 另一隊搶到並答對加分、揭曉後玩家才看到答案
        status, data = self.call("POST", "/api/player/buzz",
                                 {"player_token": loser_token})
        self.assertTrue(data["ok"])
        state = self.host("judge_correct", fraction="full")["state"]
        self.assertEqual(state["phase"], "revealed")
        self.assertEqual(state["revealed_answer"], question["answer"])
        board = {r["entity_id"]: r["score"] for r in state["leaderboard"]}
        loser_team = "team-2" if winner_name == "alice" else "team-1"
        self.assertEqual(board[loser_team], points)
        status, data = self.call("GET", f"/api/state?role=player&token={alice}")
        self.assertEqual(data["state"]["revealed_answer"], question["answer"])

        # 下一題：狀態重置、答案再次保密
        state = self.host("next_question")["state"]
        self.assertEqual(state["question_index"], 1)
        self.assertEqual(state["buzz_state"], "closed")
        self.assertEqual(state["locked_entities"], [])
        status, data = self.call("GET", f"/api/state?role=player&token={bob}")
        self.assertNotIn(state["host_question"]["answer"],
                         json.dumps(data, ensure_ascii=False))

        # 手動修正分數與斷線重連（同 token 恢復身分）
        state = self.host("adjust_score", entity_id="team-1", delta=50)["state"]
        board = {r["entity_id"]: r["score"] for r in state["leaderboard"]}
        status, data = self.call("GET", f"/api/state?role=player&token={alice}")
        self.assertEqual(data["state"]["me"]["nickname"], "小明")
        self.assertNotIn("score", data["state"]["me"])  # 手機不顯示分數

        # 結束與重置回大廳（玩家保留）
        state = self.host("finish")["state"]
        self.assertEqual(state["phase"], "finished")
        state = self.host("reset")["state"]
        self.assertEqual(state["phase"], "lobby")
        self.assertEqual(state["player_count"], 3)



class RedBlueTest(unittest.TestCase):
    """紅藍兩隊預設配色與對戰流程。"""

    @classmethod
    def setUpClass(cls):
        cls.httpd = server.make_server(bind="127.0.0.1", port=0,
                                       host_token=HOST_TOKEN, room_code="REDB")
        cls.port = cls.httpd.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def call(self, method, path, body=None, expect_error=False):
        req = urllib.request.Request(
            self.base + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            payload = json.loads(exc.read().decode())
            if expect_error:
                return exc.code, payload
            raise AssertionError(f"{method} {path} -> {exc.code}: {payload}")

    def host(self, action, **extra):
        status, data = self.call("POST", "/api/host/action",
                                 {"token": HOST_TOKEN, "action": action, **extra})
        self.assertTrue(data["ok"], data)
        return data

    def test_red_blue_teams(self):
        # 預設紅藍兩隊與配色欄位（大廳 payload）
        status, data = self.call("GET", "/api/lobby?room=REDB")
        self.assertEqual(data["mode"], "team")
        self.assertEqual(
            [(t["name"], t["color"], t["color_label"]) for t in data["teams"]],
            [("紅隊", "red", "紅色"), ("藍隊", "blue", "藍色")])
        self.assertTrue(all(t["color_hex"] for t in data["teams"]))

        # 固定兩隊：不能新增/移除；改名保留配色
        for action in ("add_team", "remove_team"):
            status, _ = self.call("POST", "/api/host/action",
                                  {"token": HOST_TOKEN, "action": action,
                                   "team_id": "team-1"}, expect_error=True)
            self.assertEqual(status, 409)
        state = self.host("rename_team", team_id="team-1", name="紅色閃電")["state"]
        self.assertEqual(state["teams"][0]["name"], "紅色閃電")
        self.assertEqual(state["teams"][0]["color"], "red")
        self.host("rename_team", team_id="team-1", name="紅隊")

        # 預設只玩核心 84 題，備用 6 題不計入
        status, data = self.call("GET", f"/api/state?role=host&token={HOST_TOKEN}")
        self.assertEqual(data["state"]["question_total"], 84)
        self.assertEqual(data["state"]["core_question_total"], 84)
        self.assertEqual(data["state"]["reserve_question_total"], 6)
        self.assertFalse(data["state"]["reserve_enabled"])
        self.assertTrue(data["state"]["reserve_available"])

        # 玩家選紅/藍隊加入，排行榜帶配色
        tokens = {}
        for nick, team in (("阿紅", "team-1"), ("阿藍", "team-2")):
            status, data = self.call("POST", "/api/player/join",
                                     {"room_code": "REDB", "nickname": nick,
                                      "team_id": team})
            tokens[nick] = data["player_token"]
        state = self.host("start_game")["state"]
        board = {r["entity_id"]: r for r in state["leaderboard"]}
        self.assertEqual(board["team-1"]["color"], "red")
        self.assertEqual(board["team-2"]["color"], "blue")

        # 跳到最後一題（第 84 題），答案不下發玩家（回合結算按繼續）
        for _ in range(83):
            state = self.host("next_question")["state"]
            if state["phase"] == "round_end":
                self.assertIsNotNone(state["settlement"])
                state = self.host("continue_round")["state"]
        self.assertEqual(state["question_index"], 83)
        self.assertEqual(state["host_question"]["round"], 4)
        status, data = self.call(
            "GET", f"/api/state?role=player&token={tokens['阿紅']}")
        raw = json.dumps(data, ensure_ascii=False)
        self.assertNotIn(state["host_question"]["answer"], raw)
        if state["host_question"]["clue_text"]:
            self.assertNotIn(state["host_question"]["clue_text"], raw)
        self.assertEqual(data["state"]["me"]["entity_color"], "red")
        self.assertEqual(data["state"]["question"]["round"], 4)

        # 藍隊搶答成功帶藍色標示，答對後排行榜藍隊得分
        self.host("open_buzz")
        status, data = self.call("POST", "/api/player/buzz",
                                 {"player_token": tokens["阿藍"]})
        self.assertTrue(data["ok"])
        self.assertEqual(data["winner"]["entity_color"], "blue")
        self.assertEqual(data["winner"]["entity_name"], "藍隊")
        state = self.host("judge_correct", fraction="full")["state"]
        board = {r["entity_id"]: r for r in state["leaderboard"]}
        self.assertGreater(board["team-2"]["score"], 0)
        self.assertEqual(state["last_result"]["entity_color"], "blue")

        # 核心 84 題玩完先回合結算，按繼續後結束；一鍵接續備用加賽題
        state = self.host("next_question")["state"]
        self.assertEqual(state["phase"], "round_end")
        self.assertEqual(state["settlement"]["round"], 4)
        state = self.host("continue_round")["state"]
        self.assertEqual(state["phase"], "finished")
        self.assertIsNotNone(state["settlement"])
        state = self.host("enable_reserve")["state"]
        self.assertEqual(state["phase"], "playing")
        self.assertEqual(state["question_index"], 84)
        self.assertEqual(state["question_total"], 90)
        self.assertTrue(state["reserve_enabled"])
        self.assertTrue(state["host_question"]["reserve"])
        self.assertEqual(state["host_question"]["round"], 5)
        status, data = self.call(
            "GET", f"/api/state?role=player&token={tokens['阿紅']}")
        raw = json.dumps(data, ensure_ascii=False)
        self.assertNotIn(state["host_question"]["answer"], raw)
        self.assertTrue(data["state"]["question"]["reserve"])
        self.host("open_buzz")
        status, data = self.call("POST", "/api/player/buzz",
                                 {"player_token": tokens["阿紅"]})
        self.assertTrue(data["ok"])
        state = self.host("judge_correct", fraction="full")["state"]
        board = {r["entity_id"]: r for r in state["leaderboard"]}
        self.assertGreater(board["team-1"]["score"], 0)

        # 重置後備用回到預設停用；大廳也可先啟用，開始即 90 題
        state = self.host("reset")["state"]
        self.assertFalse(state["reserve_enabled"])
        self.assertEqual(state["question_total"], 84)
        state = self.host("enable_reserve")["state"]
        self.assertEqual(state["question_total"], 90)
        state = self.host("start_game")["state"]
        self.assertEqual(state["question_total"], 90)
        self.assertFalse(state["host_question"]["reserve"])

        # 主持人/玩家頁含紅藍對戰呈現
        for path in ("/host", "/join"):
            with urllib.request.urlopen(self.base + path, timeout=5) as resp:
                html = resp.read().decode()
            self.assertIn("versus", html)
            self.assertIn("team-red", html)
            self.assertIn("team-blue", html)
        with urllib.request.urlopen(self.base + "/host", timeout=5) as resp:
            host_html = resp.read().decode()
        self.assertIn("enable_reserve", host_html)
        self.assertIn("備用加賽", host_html)


class SettlementTest(unittest.TestCase):
    """個人計分、回合結算、反超判定。"""

    def test_overtake_event(self):
        self.assertEqual(
            server.overtake_event({"a": 100, "b": 50},
                                  {"a": 100, "b": 150})["type"], "overtake")
        self.assertEqual(
            server.overtake_event({"a": 100, "b": 50},
                                  {"a": 100, "b": 100})["type"], "tie")
        self.assertEqual(
            server.overtake_event({"a": 100, "b": 100},
                                  {"a": 200, "b": 100})["type"], "lead")
        self.assertIsNone(server.overtake_event({"a": 100, "b": 50},
                                                {"a": 200, "b": 50}))
        self.assertIsNone(server.overtake_event({"a": 0, "b": 0},
                                                {"a": 0, "b": 0}))

    def test_personal_scores_and_round_settlement(self):
        banks = server.load_banks()
        game = server.Game(banks, room_code="SETT")
        red = game.join_player("SETT", "阿紅", "team-1")
        blue = game.join_player("SETT", "阿藍", "team-2")
        game.host_action("start_game", {})
        # 紅隊答對：隊分與個人分同步
        game.host_action("open_buzz", {})
        game.buzz(red["token"])
        state = game.host_state()
        points = state["host_question"]["award_value"]
        game.host_action("judge_correct", {"fraction": "full"})
        board = {r["player_id"]: r for r in game.player_leaderboard()}
        self.assertEqual(board[red["id"]]["score"], points)
        self.assertEqual(board[red["id"]]["round_score"], points)
        self.assertEqual(board[red["id"]]["correct_count"], 1)
        # 藍隊答錯扣分歸個人
        game.host_action("next_question", {})
        game.host_action("open_buzz", {})
        game.buzz(blue["token"])
        game.host_action("judge_wrong", {})
        board = {r["player_id"]: r for r in game.player_leaderboard()}
        self.assertLess(board[blue["id"]]["score"], 0)
        self.assertEqual(board[blue["id"]]["wrong_count"], 1)
        # 手動修正隊分不歸個人；帶 player_id 才歸屬
        before = board[red["id"]]["score"]
        game.host_action("adjust_score", {"entity_id": "team-1", "delta": 50})
        board = {r["player_id"]: r for r in game.player_leaderboard()}
        self.assertEqual(board[red["id"]]["score"], before)
        game.host_action("adjust_score", {"entity_id": "team-1",
                                          "player_id": red["id"],
                                          "delta": 30})
        board = {r["player_id"]: r for r in game.player_leaderboard()}
        self.assertEqual(board[red["id"]]["score"], before + 30)
        # 跳到回合1最後一題並結束 -> round_end 結算含隊總分與成員個人分
        while game.q_index < 20:
            game.host_action("next_question", {})
        game.host_action("next_question", {})
        self.assertEqual(game.phase, "round_end")
        settlement = game.settlement()
        self.assertEqual(settlement["round"], 1)
        red_team = next(t for t in settlement["teams"]
                        if t["entity_id"] == "team-1")
        self.assertEqual(red_team["members"][0]["nickname"], "阿紅")
        self.assertGreater(red_team["score"], 0)
        self.assertEqual(settlement["players"][0]["nickname"], "阿紅")
        # 繼續下一回合：本回合分重置、累計保留
        game.host_action("continue_round", {})
        self.assertEqual(game.phase, "playing")
        self.assertEqual(game.question["round"], 2)
        board = {r["player_id"]: r for r in game.player_leaderboard()}
        self.assertEqual(board[red["id"]]["round_score"], 0)
        self.assertEqual(board[red["id"]]["score"], before + 30)
        # 反超事件：藍隊加分超越紅隊
        game.host_action("adjust_score", {"entity_id": "team-2",
                                          "player_id": blue["id"],
                                          "delta": 10000})
        self.assertEqual(game.last_overtake["team"]["type"], "overtake")
        self.assertEqual(game.last_overtake["team_name"], "藍隊")



    def test_awards_with_ties(self):
        banks = server.load_banks()
        game = server.Game(banks, room_code="AWARD")
        a = game.join_player("AWARD", "甲", "team-1")
        b = game.join_player("AWARD", "乙", "team-2")
        c = game.join_player("AWARD", "丙", "team-2")
        game.host_action("start_game", {})
        # 甲乙同分並列 MVP、丙最低菜逼八
        game.host_action("adjust_score", {"entity_id": "team-1",
                                          "player_id": a["id"], "delta": 300})
        game.host_action("adjust_score", {"entity_id": "team-2",
                                          "player_id": b["id"], "delta": 300})
        awards = game.awards()
        self.assertEqual({r["nickname"] for r in awards["mvp"]}, {"甲", "乙"})
        self.assertEqual([r["nickname"] for r in awards["lowest"]], ["丙"])
        self.assertEqual(awards["fastest"], [])
        # 搶答答對記錄反應時間；同秒並列搶答王
        game.host_action("open_buzz", {})
        game.buzz(a["token"])
        game.winner["reaction_ms"] = 1234
        game.host_action("judge_correct", {"fraction": "full"})
        awards = game.awards()
        self.assertEqual([r["nickname"] for r in awards["fastest"]], ["甲"])
        self.assertEqual(awards["fastest"][0]["best_reaction_ms"], 1234)
        self.assertTrue(awards["fastest"][0]["best_question_answer"])
        game.player_stats[b["id"]] = {"correct": 1, "wrong": 0,
                                      "best_reaction_ms": 1234,
                                      "best_question_id": "x",
                                      "best_question_answer": "某題"}
        awards = game.awards()
        self.assertEqual({r["nickname"] for r in awards["fastest"]},
                         {"甲", "乙"})
        # 結算 payload 含三獎
        self.assertIn("awards", game.settlement())


    def test_avatar_selection_and_validation(self):
        self.assertEqual(len(server.AVATARS), 15)
        banks = server.load_banks()
        game = server.Game(banks, room_code="AVAT")
        p = game.join_player("AVAT", "阿懶", "team-1", avatar="sloth")
        self.assertEqual(p["avatar"], "sloth")
        # 非法頭像拒絕
        with self.assertRaises(server.GameError):
            game.join_player("AVAT", "壞人", "team-1", avatar="not-an-animal")
        with self.assertRaises(server.GameError):
            game.join_player("AVAT", "壞人", "team-1", avatar="<script>")
        # 未選頭像給預設值（前端預設隨機，伺服器兜底）
        q = game.join_player("AVAT", "阿鴨", "team-2")
        self.assertIn(q["avatar"], server.AVATAR_BY_ID)
        # 重連（token）恢復頭像；大廳名單/結算/頒獎都帶頭像
        me = game.player_state(p["token"])["me"]
        self.assertEqual(me["avatar"], "sloth")
        self.assertEqual(me["avatar_emoji"], "🦥")
        state = game.host_state()
        self.assertEqual(len(state["avatars"]), 15)
        listed = {r["nickname"]: r for r in state["players"]}
        self.assertEqual(listed["阿懶"]["avatar_emoji"], "🦥")
        board = {r["nickname"]: r for r in game.settlement()["players"]}
        self.assertEqual(board["阿懶"]["avatar"], "sloth")
        self.assertIn("avatar_emoji", game.awards()["mvp"][0])
        # 搶答橫幅帶頭像
        game.host_action("start_game", {})
        game.host_action("open_buzz", {})
        winner = game.buzz(p["token"])
        self.assertEqual(winner["avatar_emoji"], "🦥")



class LocalMediaTest(unittest.TestCase):
    def test_local_media_subfolders_and_no_youtube_embed(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            old = server.MEDIA_DIR
            server.MEDIA_DIR = pathlib.Path(tmp)
            try:
                (server.MEDIA_DIR / "video-masked").mkdir()
                (server.MEDIA_DIR / "video-masked" / "b4-q01.mp4").write_bytes(b"x")
                (server.MEDIA_DIR / "reveal").mkdir()
                (server.MEDIA_DIR / "reveal" / "b4-q01.mp4").write_bytes(b"y")
                self.assertEqual(server.local_media_name("b4-q01"),
                                 "video-masked/b4-q01.mp4")
                self.assertEqual(
                    server.local_media_name("b4-q01", reveal=True),
                    "reveal/b4-q01.mp4")
                self.assertIsNone(server.local_media_name("b4-q99"))
            finally:
                server.MEDIA_DIR = old
        # 主持人頁不再嵌入 YouTube（嵌入被停用且標題露答案）
        self.assertNotIn("youtube.com/embed", server.HOST_HTML)
        self.assertNotIn("iframe_api", server.HOST_HTML)
        self.assertIn("尚未下載", server.HOST_HTML)
        # 頭像名稱深色字（淺底卡上可讀）
        self.assertIn(".avatar-grid button small{display:block;"
                      "font-size:.78rem;font-weight:900;color:#1c2340",
                      server.PLAYER_HTML)


class TestModeTest(unittest.TestCase):
    """主持人單人測試模式：無真人加入、虛擬玩家模擬搶答、快速跳轉。"""

    @classmethod
    def setUpClass(cls):
        cls.httpd = server.make_server(bind="127.0.0.1", port=0,
                                      host_token=HOST_TOKEN, room_code="TSTM")
        cls.port = cls.httpd.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever,
                                      daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def call(self, method, path, body=None, expect_error=False):
        req = urllib.request.Request(
            self.base + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            payload = json.loads(exc.read().decode())
            if expect_error:
                return exc.code, payload
            raise AssertionError(f"{method} {path} -> {exc.code}: {payload}")

    def host(self, action, **extra):
        status, data = self.call("POST", "/api/host/action",
                                 {"token": HOST_TOKEN, "action": action,
                                  **extra})
        self.assertTrue(data["ok"], data)
        return data["state"]

    def test_host_only_test_mode_full_flow(self):
        # 無主持人 token 不能進測試模式；正式模式不能用測試操作
        status, _ = self.call("POST", "/api/host/action",
                              {"action": "start_test_mode"},
                              expect_error=True)
        self.assertEqual(status, 401)
        status, _ = self.call(
            "POST", "/api/host/action",
            {"token": HOST_TOKEN, "action": "test_buzz",
             "team_id": "team-1"}, expect_error=True)
        self.assertEqual(status, 409)

        # 無真人加入直接開始：紅藍各 2 名虛擬玩家、跳題清單含媒體狀態
        state = self.host("start_test_mode", bank_id="bank-4")
        self.assertTrue(state["test_mode"])
        self.assertEqual(state["phase"], "playing")
        self.assertEqual(state["player_count"], 4)
        self.assertTrue(all(p["virtual"] for p in state["players"]))
        self.assertEqual(len(state["test_questions"]), 90)
        self.assertIn("media_downloaded", state["test_questions"][0])
        self.assertIn("download_media.py --only",
                      state["test_questions"][0]["download_command"])
        # 測試模式中真人不能加入，避免污染
        status, _ = self.call("POST", "/api/player/join",
                              {"room_code": "TSTM", "nickname": "真人",
                               "team_id": "team-1"}, expect_error=True)
        self.assertEqual(status, 409)

        # 模擬紅隊搶答（指定反應時間）→ 答錯鎖定、藍隊再搶答對全分
        points = state["host_question"]["award_value"]
        state = self.host("test_buzz", team_id="team-1", reaction_ms=1500)
        self.assertEqual(state["winner"]["nickname"], "紅隊測試員A")
        self.assertEqual(state["winner"]["reaction_ms"], 1500)
        state = self.host("judge_wrong")
        self.assertEqual(state["buzz_state"], "open")
        self.assertIn("team-1", state["locked_entities"])
        # 被鎖定隊伍模擬搶答也要被拒
        status, _ = self.call(
            "POST", "/api/host/action",
            {"token": HOST_TOKEN, "action": "test_buzz",
             "team_id": "team-1", "reaction_ms": 900}, expect_error=True)
        self.assertEqual(status, 409)
        state = self.host("test_buzz", team_id="team-2", reaction_ms=800)
        self.assertEqual(state["winner"]["nickname"], "藍隊測試員A")
        state = self.host("judge_correct", fraction="full")
        board = {r["entity_id"]: r["score"] for r in state["leaderboard"]}
        self.assertEqual(board["team-1"], -(points // 2))
        self.assertEqual(board["team-2"], points)

        # 跳題（含備用題自動啟用）、跳回合結算（無獎項）、跳最終頒獎
        state = self.host("test_jump", index=10)
        self.assertEqual(state["question_index"], 10)
        self.assertEqual(state["phase"], "playing")
        state = self.host("test_jump", round=5)
        self.assertTrue(state["reserve_enabled"])
        self.assertTrue(state["host_question"]["reserve"])
        state = self.host("test_jump", question_id="b4-q01")
        self.assertEqual(state["question_index"], 0)
        state = self.host("test_jump_settlement")
        self.assertEqual(state["phase"], "round_end")
        self.assertIsNotNone(state["settlement"])
        self.assertEqual(len(state["settlement"]["teams"]), 2)
        state = self.host("test_jump_awards")
        self.assertEqual(state["phase"], "finished")
        awards = state["settlement"]["awards"]
        self.assertEqual(awards["mvp"][0]["nickname"], "藍隊測試員A")
        self.assertEqual(awards["fastest"][0]["best_reaction_ms"], 800)
        self.assertTrue(awards["lowest"])

        # 退出測試模式：虛擬玩家與分數清除、回大廳、真人可再加入
        state = self.host("exit_test_mode")
        self.assertFalse(state["test_mode"])
        self.assertEqual(state["phase"], "lobby")
        self.assertEqual(state["player_count"], 0)
        self.assertTrue(all(r["score"] == 0 for r in state["leaderboard"]))
        status, data = self.call("POST", "/api/player/join",
                                 {"room_code": "TSTM", "nickname": "真人",
                                  "team_id": "team-1"})
        self.assertTrue(data["ok"], data)
        # 正式開始不含虛擬玩家
        state = self.host("start_game")
        self.assertEqual(state["player_count"], 1)
        self.assertFalse(any(p["virtual"] for p in state["players"]))
        # 主持人頁有測試模式入口與標示
        self.assertIn("🧪 測試模式（單人，不需玩家加入）", server.HOST_HTML)
        self.assertIn("測試模式控制台", server.HOST_HTML)
        self.assertIn("退出測試模式", server.HOST_HTML)


class PhoneNoScoreTest(unittest.TestCase):
    """手機不顯示分數、無搶答鈕：只作答，播放與分數全在電視。"""
    def test_player_page_has_no_buzz_or_scores(self):
        html = server.PLAYER_HTML
        self.assertNotIn('id="buzz"', html)
        self.assertNotIn('id="miniscore"', html)
        self.assertNotIn('id="boardcard"', html)
        self.assertIn('id="answerbox"', html)


class PhoneFocusTest(unittest.TestCase):
    """手機極簡版面：加入後隱藏標題、一行資訊、大面積看電視/作答區。"""

    def test_player_page_phone_focus_layout(self):
        html = server.PLAYER_HTML
        # 加入後全階段 phone-focus，隱藏派對標題與題目提示
        self.assertIn("classList.add('phone-focus')", html)
        self.assertIn("body.phone-focus #partyhead,"
                      "body.phone-focus #qprompt{display:none}", html)
        self.assertIn('id="partyhead"', html)
        self.assertIn('id="topcard"', html)
        # 未開放作答：大面積看電視等待區（至少約 60vh）；開放作答時隱藏
        self.assertIn('id="waitbox"', html)
        self.assertIn("#waitbox{flex:1;min-height:62vh", html)
        self.assertIn("body.answering #waitbox{display:none}", html)
        self.assertIn("classList.toggle('answering',", html)
        # 作答區撐滿剩餘空間，選項是大按鈕
        self.assertIn("#answerbox{flex:1;min-height:62vh;display:flex", html)
        self.assertIn("#options button{min-height:10vh}", html)
        # 結算/頒獎手機只提示看電視（分數與獎項只在電視）
        self.assertIn("看電視結算", html)
        self.assertIn("看電視頒獎", html)
        # 加入畫面不變；主持人頁不受影響
        self.assertIn('id="avatargrid"', html)
        self.assertIn('id="teambtns"', html)
        self.assertNotIn('id="waitbox"', server.HOST_HTML)
        # 作答函式須在玩家頁（非主持人頁）
        self.assertIn("function renderAnswerBox(S)", html)
        self.assertNotIn("function renderAnswerBox", server.HOST_HTML)


class PhoneAnswerTest(unittest.TestCase):
    def test_everyone_answers_no_buzz_no_phone_scores(self):
        srv = server
        game = srv.Game(srv.load_banks(), room_code="TEST")
        game.host_action("select_bank", {"bank_id": "bank-4"})
        red = game.join_player("TEST", "小紅", "team-1", None)
        blue = game.join_player("TEST", "小藍", "team-2", None)
        game.host_action("start_game", {})
        self.assertEqual(game.answer_format(), "choice")
        opts = game.question_options()
        self.assertEqual(len(opts), 4)
        self.assertIn(game.question["answer"], opts)
        # 未開放不能作答
        with self.assertRaises(srv.GameError):
            game.submit_answer(red["token"], game.question["answer"])
        game.host_action("open_answering", {})
        # 每個人都能回答（不搶答）
        game.submit_answer(red["token"], game.question["answer"])
        wrong = [o for o in opts if o != game.question["answer"]][0]
        game.submit_answer(blue["token"], wrong)
        with self.assertRaises(srv.GameError):  # 不能重複作答
            game.submit_answer(red["token"], wrong)
        # 手機 payload 不含分數/排行榜
        ps = game.player_state(red["token"])
        self.assertEqual(ps["leaderboard"], [])
        self.assertNotIn("score", ps["me"])
        self.assertTrue(ps["me"]["submitted"])
        # 全員作答完就自動結算並公布，不等題目播完，也不需主持人按
        self.assertEqual(game.phase, "revealed")
        points = game.base_value(game.question)
        self.assertGreaterEqual(game.player_scores.get(red["id"]), points)
        self.assertEqual(game.scores.get("team-1"),
                         game.player_scores.get(red["id"]))
        self.assertEqual(game.scores.get("team-2", 0), 0)
        self.assertEqual(game.phase, "revealed")
        self.assertEqual(len(game.host_state()["submissions"]), 2)

class SoloModeTest(unittest.TestCase):
    """個人計分：不分隊，每個人各自累計。"""

    def setUp(self):
        self.game = server.Game(server.load_banks(), room_code="SOLO")
        self.game._later = lambda *args: None
        self.game.host_action("select_bank", {"bank_id": "bank-9"})
        self.game.host_action("set_answer_mode", {"answer_mode": "choice"})

    def join(self, name, team=None):
        return self.game.join_player("SOLO", name, team)

    def test_each_player_scores_alone(self):
        game = self.game
        game.host_action("set_mode", {"mode": "solo"})
        a, b, c = (self.join(n) for n in "甲乙丙")
        self.assertIsNone(a["team_id"])
        game.host_action("start_game", {})
        game._countdown_done(game.question_seq)
        right = game.question["answer"]
        game.submit_answer(a["token"], right)
        game.submit_answer(b["token"], "", unknown=True)
        game.submit_answer(c["token"], right)
        self.assertEqual(game.phase, "revealed")
        game.host_action("publish_scores", {})
        state = game.host_state()
        self.assertEqual(len(state["leaderboard"]), 3)
        board = {r["entity_id"]: r["score"] for r in state["leaderboard"]}
        self.assertEqual(board, {p["id"]: game.player_scores.get(p["id"], 0)
                                 for p in (a, b, c)})
        self.assertGreater(board[a["id"]], board[c["id"]])
        self.assertEqual(board[b["id"]], 0)
        game.host_action("adjust_score", {"entity_id": b["id"], "delta": 100})
        self.assertEqual((game.scores[b["id"]], game.player_scores[b["id"]]),
                         (100, 100))

    def test_back_to_teams_gives_everyone_a_team(self):
        game = self.game
        self.join("紅", "team-1")
        game.host_action("set_mode", {"mode": "solo"})
        for name in "乙丙丁":
            self.join(name)
        game.host_action("set_mode", {"mode": "team"})
        teams = [p["team_id"] for p in game.players.values()]
        self.assertEqual(teams[0], "team-1")
        self.assertEqual(sorted(teams), ["team-1"] * 2 + ["team-2"] * 2)

    def test_mode_is_locked_during_a_game_and_kept_after_reset(self):
        game = self.game
        game.host_action("set_mode", {"mode": "solo"})
        self.join("甲")
        game.host_action("start_game", {})
        with self.assertRaises(server.GameError):
            game.host_action("set_mode", {"mode": "team"})
        game.host_action("reset", {})
        self.assertEqual(game.mode, "solo")

    def test_test_mode_restores_solo(self):
        for leave in ("exit_test_mode", "reset"):
            self.game.host_action("set_mode", {"mode": "solo"})
            self.game.host_action("start_test_mode", {})
            self.assertEqual(self.game.mode, "team")
            self.game.host_action(leave, {})
            self.assertEqual(self.game.mode, "solo")


class NoNativeDialogTest(unittest.TestCase):
    def test_pages_never_open_browser_dialogs(self):
        """瀏覽器原生視窗會讓電視退出全螢幕。"""
        for html in (server.HOST_HTML, server.PLAYER_HTML, server.LANDING_HTML):
            self.assertNotRegex(html, r"\b(alert|confirm|prompt)\(")


class CountdownTest(unittest.TestCase):
    def test_countdown_then_auto_open(self):
        game = server.Game(server.load_banks(), room_code="TEST")
        game.host_action("select_bank", {"bank_id": "bank-4"})
        game.join_player("TEST", "小紅", "team-1", None)
        game.host_action("start_game", {})
        self.assertFalse(game.answering_open)
        self.assertGreater(game.host_state()["countdown_seconds"], 0)
        game._countdown_done(game.question_seq)
        self.assertTrue(game.answering_open)

class Bank8NewTypesTest(unittest.TestCase):
    def test_bank8_pure_music_and_new_types(self):
        banks = server.load_banks()
        self.assertIn("bank-8", banks)
        qs = banks["bank-8"]["questions"]
        self.assertEqual(len(qs), 90)
        self.assertTrue(all(q["type"].startswith("music") for q in qs))
        types = {q["type"] for q in qs}
        self.assertTrue({"music_intro", "music_mv_muted", "music_lyrics",
                         "music_lyrics_text", "music_bridge",
                         "music_ending"} <= types)
        self.assertEqual(len({q["answer"] for q in qs}), 90)

    def test_lyrics_text_payload_clue_without_answer(self):
        game = server.Game(server.load_banks(), room_code="TEST")
        game.host_action("select_bank", {"bank_id": "bank-8"})
        game.join_player("TEST", "小紅", "team-1", None)
        game.host_action("start_test_mode", {"bank_id": "bank-8"})
        idx = next(i for i, q in enumerate(game.active_questions())
                   if q["type"] == "music_lyrics_text")
        game.host_action("test_jump", {"index": idx})
        pub = game._public_question()
        self.assertTrue(pub["clue_text"])
        self.assertNotIn(game.question["answer"], json.dumps(pub, ensure_ascii=False))
        self.assertEqual(game.answer_format(), "choice")
        idx = next(i for i, q in enumerate(game.active_questions())
                   if q["type"] == "music_mv_muted")
        game.host_action("test_jump", {"index": idx})
        self.assertEqual(game.answer_format(), "choice")
        self.assertIsNone(game._public_question()["clue_text"])


class ThemedBanksTest(unittest.TestCase):
    """bank-9～24 主題題組：40 題、60 秒副歌＋MV 揭曉、歌詞存本機。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        old = server.MEDIA_DIR
        self.addCleanup(lambda: setattr(server, "MEDIA_DIR", old))
        server.MEDIA_DIR = pathlib.Path(self.tmp.name)
        for name in ("lyrics", "reveal", "audio-only", "video-masked"):
            (server.MEDIA_DIR / name).mkdir()
        self.banks = server.load_banks()

    def _game_at(self, bank_id, kind):
        game = server.Game(self.banks, room_code="TEST")
        game.host_action("select_bank", {"bank_id": bank_id})
        game.host_action("start_test_mode", {"bank_id": bank_id})
        idx = next(i for i, q in enumerate(game.active_questions())
                   if q["type"] == kind)
        game.host_action("test_jump", {"index": idx})
        return game, idx

    def test_banks_are_in_numeric_order(self):
        self.assertEqual(list(self.banks), [f"bank-{i}" for i in range(1, 25)])

    def test_themes_without_repeats(self):
        answers = []
        for i in range(9, 25):
            bank = self.banks[f"bank-{i}"]
            self.assertTrue(bank["theme"])
            self.assertEqual(len(bank["questions"]), 40)
            answers += [q["answer"] for q in bank["questions"]]
        self.assertEqual(len(set(answers)), 640)

    def test_lyrics_come_from_local_file(self):
        game, idx = self._game_at("bank-9", "music_lyrics_zhuyin")
        q = game.question
        self.assertIsNone(game._public_question()["clue_text"])
        self.assertFalse(game._test_question_list()[idx]["media_downloaded"])
        (server.MEDIA_DIR / "lyrics" / f"{q['id']}.json").write_text(
            json.dumps({"original": ["測試原文"], "lines": ["測試"],
                        "zhuyin": ["ㄘㄜˋ ㄕˋ"]}), encoding="utf-8")
        public = game._public_question()
        self.assertEqual(public["clue_text"], "ㄘㄜˋ ㄕˋ")
        self.assertNotIn("測試原文", json.dumps(public, ensure_ascii=False))
        self.assertTrue(game._test_question_list()[idx]["media_downloaded"])
        self.assertEqual(game.host_state()["host_question"]["clue_original"], "測試原文")
        self.assertEqual(game.answer_format(), "choice")

    def test_emoji_needs_no_download_and_options_stay_in_theme(self):
        game, _ = self._game_at("bank-17", "music_emoji")
        self.assertTrue(game._public_question()["clue_text"])
        self.assertTrue(server.media_ready(game.question))
        self.assertEqual(len(game.question_options()), 4)
        # 表情符號題一律用輸入，選「全部四選一」也一樣
        game.host_action("set_answer_mode", {"answer_mode": "choice"})
        self.assertEqual(game.answer_format(), "input")
        # 西洋題組的選項不混進其他主題（中日韓）的歌
        for q in self.banks["bank-17"]["questions"]:
            for option in game.question_options(q):
                self.assertNotRegex(option, r"[\u3040-\u30ff\u4e00-\u9fff]")

    def test_options_confusing_and_not_already_revealed(self):
        game = server.Game(self.banks, room_code="TEST")
        for n in range(9, 17):
            seen = set()
            for q in self.banks[f"bank-{n}"]["questions"]:
                options = game.question_options(q)
                self.assertEqual(len(set(options)), 4)
                self.assertFalse(seen & (set(options) - {q["answer"]}), q["id"])
                seen.add(q["answer"])
        q = next(q for q in self.banks["bank-12"]["questions"]
                 if q["answer"].startswith("《告白氣球》"))
        self.assertTrue(all("周杰倫" in o for o in game.question_options(q)))

    def test_choice_wrong_same_artist_gets_nothing(self):
        game = server.Game(self.banks, room_code="TEST")
        game.host_action("select_bank", {"bank_id": "bank-12"})
        game.host_action("set_answer_mode", {"answer_mode": "choice"})
        red = game.join_player("TEST", "小明", "team-1", None)
        game.join_player("TEST", "小華", "team-2", None)
        game.host_action("start_game", {})
        self.assertTrue(game.question["answer"].startswith("《告白氣球》"))
        game.question["type"] = "music_chorus"  # 原本是表情符號題，一律用輸入
        game.host_action("open_answering", {})
        wrong = next(o for o in game.question_options()
                     if o != game.question["answer"])
        self.assertIn("周杰倫", wrong)
        game.submit_answer(red["token"], wrong)
        sub = game.submissions[red["id"]]
        self.assertFalse(sub["title_ok"] or sub["artist_ok"])

    def test_display_sound_mutes_host(self):
        game = server.Game(self.banks, room_code="TEST")
        self.assertFalse(game.host_state()["display_sound"])
        tv = game.subscribe("host", None, display_sound=True)
        self.assertTrue(game.host_state()["display_sound"])
        game.host_action("media_control", {"command": "pause"})
        self.assertEqual(game.host_state()["media_command"]["command"], "pause")
        game.unsubscribe(tv)
        self.assertFalse(game.host_state()["display_sound"])

    def test_game_ends_after_last_question_without_reserve(self):
        game = server.Game(self.banks, room_code="TEST")
        game.host_action("select_bank", {"bank_id": "bank-9"})
        self.assertEqual(len(game.active_questions()), 40)
        with self.assertRaises(server.GameError):
            game.host_action("enable_reserve", {})
