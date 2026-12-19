#!/usr/bin/env python3
"""跨年同樂活動：本機 Wi-Fi 手機搶答伺服器（Python 標準函式庫、零第三方依賴）。

啟動：python3 server.py [--port 8765]
主持人筆電與玩家手機連同一個 Wi-Fi；主持人開投影頁，玩家掃 QR code 加入搶答。
即時同步用 Server-Sent Events 廣播，玩家以 POST 搶答，伺服器以收到時間判定第一名。
答案只存在伺服器端與主持人 payload，玩家 payload 以白名單組裝（見 data/schema.md）。
"""
import argparse
import json
import mimetypes
import pathlib
import queue
import random
import re
import secrets
import socket
import string
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ROOT = pathlib.Path(__file__).resolve().parent
BANKS_DIR = ROOT / "data" / "banks"
# 本機媒體（scripts/download_media.py 下載處理，.gitignore 排除，不進公開 repo）。
# 依題型分資料夾，檔名一律 {question_id}，內容為已剪好/遮蔽片段，播放從 0 秒起算：
#   media/audio-only/ 猜歌音訊、media/video-masked/ 片段遮蔽版、
#   media/stills-masked/ 截圖遮蔽版、media/reveal/ 揭曉未遮蔽版。
# YouTube 嵌入常被停用且標題露答案，主持人頁只播本機檔，不再嵌入 YouTube。
MEDIA_DIR = ROOT / "media"
MEDIA_EXTS = (".mp4", ".m4a", ".mp3", ".webm", ".jpg", ".jpeg", ".png", ".webp")
MEDIA_SUBDIRS = ("audio-only", "video-masked", "stills-masked", "reveal")
# 主持人 token 存本機檔案（gitignore），重啟伺服器沿用同一連結，
# 避免舊分頁 token 失效變空白頁；--new-token 可換新。
HOST_TOKEN_FILE = ROOT / ".host-token"


def load_or_create_host_token(rotate=False, path=HOST_TOKEN_FILE):
    if not rotate and path.exists():
        token = path.read_text(encoding="utf-8").strip()
        if len(token) >= 16:
            return token
    token = secrets.token_urlsafe(24)
    path.write_text(token + "\n", encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return token


class QuietThreadingHTTPServer(ThreadingHTTPServer):
    """瀏覽器關閉/重整造成的連線重置不印 traceback（非故障）。"""
    daemon_threads = True

    def handle_error(self, request, client_address):
        import sys
        if isinstance(sys.exc_info()[1], (ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def local_media_name(question_id, reveal=False):
    subdirs = ("reveal",) if reveal else MEDIA_SUBDIRS[:3]
    for sub in subdirs:
        for ext in MEDIA_EXTS:
            if (MEDIA_DIR / sub / f"{question_id}{ext}").is_file():
                return f"{sub}/{question_id}{ext}"
    if not reveal:  # 相容舊版扁平 media/{id}.ext
        for ext in MEDIA_EXTS:
            if (MEDIA_DIR / f"{question_id}{ext}").is_file():
                return f"{question_id}{ext}"
    return None


def local_media_version(question_id, reveal=False):
    name = local_media_name(question_id, reveal=reveal)
    if not name:
        return None
    try:
        return int((MEDIA_DIR / name).stat().st_mtime)
    except OSError:
        return None


TYPE_LABELS = {
    "drama_clip": "台劇片段", "drama_still": "台劇畫面", "drama_quote": "經典台詞",
    "drama_meme": "八點檔迷因", "music_intro": "音樂前奏", "music_lyrics": "歌詞關鍵字",
    "music_bridge": "Bridge 段落", "music_ending": "結尾前 10 秒",
    "drama_theme_song": "主題曲猜劇",
}
HOST_TIPS = {
    "drama_clip": "主持人提示：播放片段（遮劇名與台標）後開放搶答。",
    "drama_still": "主持人提示：顯示劇照／場景畫面後開放搶答。",
    "drama_quote": "主持人提示：唸出或播放經典台詞後開放搶答。",
    "drama_meme": "主持人提示：顯示迷因圖／名場面後開放搶答。",
    "music_intro": "主持人提示：播放前奏 5–10 秒後開放搶答。",
    "music_lyrics": "主持人提示：顯示歌詞關鍵字後開放搶答。",
    "music_bridge": "主持人提示：播放 bridge 段落後開放搶答。",
    "music_ending": "主持人提示：播放結尾前 10 秒後開放搶答。",
    "drama_theme_song": "主持人提示：只播放主題曲聲音猜劇名，歌名/歌手可作加分。",
}

# 預設紅藍兩隊（配色固定，隊名可改；呈現同時帶隊名文字，色盲友善）
DEFAULT_TEAMS = [
    {"id": "team-1", "name": "紅隊", "color": "red", "color_hex": "#e53935", "color_label": "紅色"},
    {"id": "team-2", "name": "藍隊", "color": "blue", "color_hex": "#1e88e5", "color_label": "藍色"},
]

# ---------------------------------------------------------------- QR code ---
# 離線 QR 產生器（byte mode、錯誤修正等級 M、版本 1–10），依 QR Code 規格
# （ISO/IEC 18004）以標準函式庫實作，輸出 SVG，不依賴 CDN／外部 API。
# 遮罩固定用 pattern 0（規格允許任一遮罩，解碼端讀 format information 還原）。

_QR_EC_M = {  # version: (每區塊 EC codewords, [(區塊數, 每區塊 data codewords), ...])
    1: (10, [(1, 16)]), 2: (16, [(1, 28)]), 3: (26, [(1, 44)]),
    4: (18, [(2, 32)]), 5: (24, [(2, 43)]), 6: (16, [(4, 27)]),
    7: (18, [(4, 31)]), 8: (22, [(2, 38), (2, 39)]),
    9: (22, [(3, 36), (2, 37)]), 10: (26, [(4, 43), (1, 44)]),
}
_QR_ALIGN = {
    1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34],
    7: [6, 22, 38], 8: [6, 24, 42], 9: [6, 26, 46], 10: [6, 28, 50],
}
_QR_REMAINDER = {1: 0, 2: 7, 3: 7, 4: 7, 5: 7, 6: 7, 7: 0, 8: 0, 9: 0, 10: 0}

_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a, b):
    return 0 if a == 0 or b == 0 else _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator(degree):
    poly = [1]
    for i in range(degree):
        poly = _poly_mul(poly, [1, _GF_EXP[i]])
    return poly


def _poly_mul(p, q):
    out = [0] * (len(p) + len(q) - 1)
    for i, a in enumerate(p):
        for j, b in enumerate(q):
            out[i + j] ^= _gf_mul(a, b)
    return out


def _rs_ec(data, ec_len):
    gen = _rs_generator(ec_len)
    rem = [0] * ec_len
    for byte in data:
        factor = byte ^ rem.pop(0)
        rem.append(0)
        for i in range(ec_len):
            rem[i] ^= _gf_mul(gen[i + 1], factor)
    return rem


def _qr_data_codewords(data: bytes, version: int):
    ec_len, groups = _QR_EC_M[version]
    total_data = sum(n * d for n, d in groups)
    bits = []

    def put(value, length):
        for i in range(length - 1, -1, -1):
            bits.append((value >> i) & 1)

    put(0b0100, 4)                                # byte mode
    put(len(data), 16 if version >= 10 else 8)    # 字元數
    for byte in data:
        put(byte, 8)
    capacity = total_data * 8
    put(0, min(4, capacity - len(bits)))          # terminator
    while len(bits) % 8:
        bits.append(0)
    codewords = []
    for i in range(0, len(bits), 8):
        byte = 0
        for bit in bits[i:i + 8]:
            byte = (byte << 1) | bit
        codewords.append(byte)
    pad = [0xEC, 0x11]
    k = 0
    while len(codewords) < total_data:
        codewords.append(pad[k % 2])
        k += 1
    # 切區塊、算 EC、交錯
    blocks, pos = [], 0
    for count, size in groups:
        for _ in range(count):
            block = codewords[pos:pos + size]
            pos += size
            blocks.append((block, _rs_ec(block, ec_len)))
    out = []
    for i in range(max(len(b[0]) for b in blocks)):
        for block, _ in blocks:
            if i < len(block):
                out.append(block[i])
    for i in range(ec_len):
        for _, ec in blocks:
            out.append(ec[i])
    return out


def _qr_format_bits(mask: int) -> int:
    data = (0b00 << 3) | mask  # EC level M indicator = 00
    rem = data
    for _ in range(10):
        rem = (rem << 1) ^ ((rem >> 9) * 0x537)
    return ((data << 10) | rem) ^ 0x5412


def _qr_version_bits(version: int) -> int:
    rem = version
    for _ in range(12):
        rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
    return (version << 12) | rem


def qr_matrix(text: str):
    """回傳 QR 模組矩陣 list[list[bool]]（True=黑），不含 quiet zone。"""
    data = text.encode("utf-8")
    version = None
    for v in range(1, 11):
        total_data = sum(n * d for n, d in _QR_EC_M[v][1])
        header = 4 + (16 if v >= 10 else 8)
        if header + len(data) * 8 <= total_data * 8:
            version = v
            break
    if version is None:
        raise ValueError("內容太長，超過 QR 版本 10-M 容量")
    size = version * 4 + 17
    modules = [[False] * size for _ in range(size)]
    is_func = [[False] * size for _ in range(size)]

    def set_func(x, y, dark):
        if 0 <= x < size and 0 <= y < size:
            modules[y][x] = dark
            is_func[y][x] = True

    # timing
    for i in range(size):
        set_func(6, i, i % 2 == 0)
        set_func(i, 6, i % 2 == 0)
    # finder patterns + separators
    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                dist = max(abs(dx), abs(dy))
                set_func(cx + dx, cy + dy, dist != 2 and dist != 4)
    # alignment patterns
    centers = _QR_ALIGN[version]
    for cy in centers:
        for cx in centers:
            if is_func[cy][cx]:
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    set_func(cx + dx, cy + dy, max(abs(dx), abs(dy)) != 1)
    # format information 佔位（先保留，資料放完再填）
    for i in range(6):
        set_func(8, i, False)
    set_func(8, 7, False)
    set_func(8, 8, False)
    set_func(7, 8, False)
    for i in range(9, 15):
        set_func(14 - i, 8, False)
    for i in range(8):
        set_func(size - 1 - i, 8, False)
    for i in range(8, 15):
        set_func(8, size - 15 + i, False)
    set_func(8, size - 8, True)  # dark module
    # version information
    if version >= 7:
        vbits = _qr_version_bits(version)
        for i in range(18):
            bit = ((vbits >> i) & 1) == 1
            set_func(size - 11 + i % 3, i // 3, bit)
            set_func(i // 3, size - 11 + i % 3, bit)
    # 資料位元（含 remainder bits）
    codewords = _qr_data_codewords(data, version)
    bits = []
    for byte in codewords:
        for i in range(7, -1, -1):
            bits.append((byte >> i) & 1)
    bits.extend([0] * _QR_REMAINDER[version])
    # zigzag 放置 + mask 0
    idx = 0
    upward = True
    col = size - 1
    while col >= 1:
        if col == 6:
            col = 5
        rows = range(size - 1, -1, -1) if upward else range(size)
        for row in rows:
            for c in (col, col - 1):
                if not is_func[row][c]:
                    bit = bits[idx] if idx < len(bits) else 0
                    idx += 1
                    if (row + c) % 2 == 0:  # mask pattern 0
                        bit ^= 1
                    modules[row][c] = bit == 1
        upward = not upward
        col -= 2
    # format information（mask 0）
    fbits = _qr_format_bits(0)

    def fbit(i):
        return ((fbits >> i) & 1) == 1

    for i in range(6):
        set_func(8, i, fbit(i))
    set_func(8, 7, fbit(6))
    set_func(8, 8, fbit(7))
    set_func(7, 8, fbit(8))
    for i in range(9, 15):
        set_func(14 - i, 8, fbit(i))
    for i in range(8):
        set_func(size - 1 - i, 8, fbit(i))
    for i in range(8, 15):
        set_func(8, size - 15 + i, fbit(i))
    set_func(8, size - 8, True)
    return modules


def qr_svg(text: str, scale: int = 12, border: int = 4) -> str:
    modules = qr_matrix(text)
    size = len(modules)
    dim = (size + border * 2) * scale
    rects = []
    for y, row in enumerate(modules):
        for x, dark in enumerate(row):
            if dark:
                rects.append(
                    f'<rect x="{(x + border) * scale}" y="{(y + border) * scale}" '
                    f'width="{scale}" height="{scale}"/>'
                )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{dim}" height="{dim}" '
        f'viewBox="0 0 {dim} {dim}" role="img" aria-label="加入 QR code">'
        f'<rect width="{dim}" height="{dim}" fill="#ffffff"/>'
        f'<g fill="#000000">{"".join(rects)}</g></svg>'
    )


# ------------------------------------------------------------- 遊戲狀態 ---

def load_banks():
    banks = {}
    for path in sorted(BANKS_DIR.glob("bank-*.json")):
        doc = json.loads(path.read_text(encoding="utf-8"))
        banks[doc["bank_id"]] = doc
    return banks


def lan_ip_candidates():
    candidates = []

    def add(ip):
        if ip and not ip.startswith("127.") and ip not in candidates:
            candidates.append(ip)

    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("8.8.8.8", 80))  # 只查路由，不真的送資料
        add(sock.getsockname()[0])
        sock.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            add(info[4][0])
    except OSError:
        pass

    def rank(ip):
        private = ip.startswith(("192.168.", "10.")) or bool(
            re.match(r"172\.(1[6-9]|2\d|3[01])\.", ip))
        return (0 if private else 1, ip)

    return sorted(candidates, key=rank)



def overtake_event(prev_scores, new_scores):
    """比較加分前後領先狀態，回傳反超/追平事件或 None。

    prev/new: {entity_id: score}。領先易主 -> overtake；
    原領先被追平 -> tie；平手被打破 -> lead；其餘 None。
    """
    def leaders(scores):
        if not scores:
            return set()
        top = max(scores.values())
        return {k for k, v in scores.items() if v == top}
    prev_leaders, new_leaders = leaders(prev_scores), leaders(new_scores)
    if len(prev_leaders) == 1 and len(new_leaders) == 1:
        if prev_leaders != new_leaders:
            return {"type": "overtake",
                    "leader_id": next(iter(new_leaders)),
                    "previous_leader_id": next(iter(prev_leaders))}
        return None
    if len(prev_leaders) == 1 and len(new_leaders) > 1:
        return {"type": "tie", "leader_id": None,
                "previous_leader_id": next(iter(prev_leaders)),
                "tied_ids": sorted(new_leaders)}
    if len(prev_leaders) > 1 and len(new_leaders) == 1:
        return {"type": "lead", "leader_id": next(iter(new_leaders)),
                "previous_leader_id": None}
    return None


# 15 個搞笑動物頭像：玩家加入時選一個（emoji＋底色＋配件），伺服器只接受清單內的 id。
AVATARS = [
    {"id": "sloth", "emoji": "🦥", "name": "樹懶", "bg": "#a1887f", "accessory": "😴"},
    {"id": "alpaca", "emoji": "🦙", "name": "羊駝", "bg": "#f8bbd0", "accessory": "🎀"},
    {"id": "flamingo", "emoji": "🦩", "name": "紅鶴", "bg": "#f48fb1", "accessory": "🕶️"},
    {"id": "hedgehog", "emoji": "🦔", "name": "刺蝟", "bg": "#ffcc80", "accessory": "🍎"},
    {"id": "octopus", "emoji": "🐙", "name": "章魚", "bg": "#ce93d8", "accessory": "🎩"},
    {"id": "owl", "emoji": "🦉", "name": "貓頭鷹", "bg": "#90caf9", "accessory": "🤓"},
    {"id": "dino", "emoji": "🦖", "name": "恐龍", "bg": "#a5d6a7", "accessory": "👑"},
    {"id": "frog", "emoji": "🐸", "name": "青蛙", "bg": "#c5e1a5", "accessory": "🎤"},
    {"id": "duck", "emoji": "🦆", "name": "鴨子", "bg": "#fff59d", "accessory": "🧢"},
    {"id": "pig", "emoji": "🐷", "name": "豬", "bg": "#f8bbd0", "accessory": "💰"},
    {"id": "fox", "emoji": "🦊", "name": "狐狸", "bg": "#ffab91", "accessory": "🧣"},
    {"id": "panda", "emoji": "🐼", "name": "熊貓", "bg": "#e0e0e0", "accessory": "🎋"},
    {"id": "lion", "emoji": "🦁", "name": "獅子", "bg": "#ffe082", "accessory": "🏆"},
    {"id": "koala", "emoji": "🐨", "name": "無尾熊", "bg": "#bcaaa4", "accessory": "🌿"},
    {"id": "unicorn", "emoji": "🦄", "name": "獨角獸", "bg": "#e1bee7", "accessory": "🌈"},
]
AVATAR_BY_ID = {a["id"]: a for a in AVATARS}


class GameError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class Game:
    """伺服器權威狀態機。所有變更在 lock 內完成，搶答以伺服器收到時間判定。"""

    def __init__(self, banks, room_code=None, port=8765):
        self.banks = banks
        self.port = port
        self.room_code = room_code or "".join(
            secrets.choice(string.ascii_uppercase + string.digits) for _ in range(4))
        self.lock = threading.RLock()
        self.subscribers = []  # [(queue, role, player_token)]
        ips = lan_ip_candidates()
        self.join_ip = ips[0] if ips else "127.0.0.1"
        self.reset_all()

    def reset_all(self):
        self.phase = "lobby"  # lobby | playing | revealed | finished
        self.mode = "team"    # team | solo
        self.bank_id = sorted(self.banks)[0] if self.banks else None
        self.teams = [dict(t) for t in DEFAULT_TEAMS]
        self.team_seq = 2
        self.players = {}     # player_id -> dict（含 token，不外送）
        self.player_seq = 0
        self.scores = {}      # entity_id（team id 或 solo 的 player id）-> 分數
        self.player_scores = {}       # player_id -> 個人累計分（答對/答錯歸搶答者）
        self.player_round_scores = {} # player_id -> 本回合個人分
        self.team_round_scores = {}   # entity_id -> 本回合隊伍分
        self.player_stats = {}        # player_id -> {correct, wrong}
        self.settlement_round = None  # round_end 時結算的回合
        self.last_overtake = None     # 最近反超/追平事件（含 seq）
        self.overtake_seq = 0
        self.wrong_penalty = "half"  # none | half | full
        self.answer_mode = "mixed"  # mixed | choice | input（手機作答方式）
        self.reserve_enabled = False  # 備用加賽題預設不計入核心流程
        self.q_index = 0
        self.buzz_state = "closed"   # closed | open | locked
        self.winner = None
        self.locked_entities = set()
        self.attempts = []
        self.hint_shown = False
        self.open_at = None
        self.message = "等待主持人開始"
        self.last_result = None
        self.test_mode = False  # 主持人單人測試模式（虛擬玩家，不需真人加入）
        self.test_buzz_counts = {}
        self.answering_open = False  # 全員手機作答（不搶答）
        self.submissions = {}        # player_id -> {answer, auto_match, reaction_ms}
        self.scored = False          # 本題已結算
        self.submissions_visible = False  # 主持人秀出全員回答
        self.countdown_until = None  # 每題開始前倒數 3 秒（monotonic）
        self.question_seq = 0        # 倒數計時器防舊題觸發
        self.scores_published = True  # 主持人按「公佈分數」後才更新電視分數
        self.scores_snapshot = {}
        self.player_scores_snapshot = {}

    # -- 基本查詢 ---------------------------------------------------------
    @property
    def bank(self):
        return self.banks.get(self.bank_id)

    def core_questions(self):
        if not self.bank:
            return []
        return [q for q in self.bank["questions"] if not q.get("reserve")]

    def reserve_questions(self):
        if not self.bank:
            return []
        return [q for q in self.bank["questions"] if q.get("reserve")]

    def active_questions(self):
        """預設只出核心題；主持人啟用備用加賽後接續備用題。"""
        questions = self.core_questions()
        if self.reserve_enabled:
            questions = questions + self.reserve_questions()
        return questions

    @property
    def question(self):
        if not self.bank or self.phase in ("lobby", "finished", "round_end"):
            return None
        questions = self.active_questions()
        return questions[self.q_index] if self.q_index < len(questions) else None

    def join_url(self):
        return f"http://{self.join_ip}:{self.port}/join?room={self.room_code}"

    def entity_of(self, player):
        return player["team_id"] if self.mode == "team" else player["id"]

    def entity_name(self, entity_id):
        if self.mode == "team":
            for team in self.teams:
                if team["id"] == entity_id:
                    return team["name"]
            return entity_id
        player = self.players.get(entity_id)
        return player["nickname"] if player else entity_id

    def entity_color(self, entity_id):
        """回傳隊伍配色欄位（紅/藍）；個人模式為 None。"""
        if self.mode == "team":
            for team in self.teams:
                if team["id"] == entity_id:
                    return {k: team.get(k) for k in
                            ("color", "color_hex", "color_label")}
        return {"color": None, "color_hex": None, "color_label": None}

    def _display_score(self, entity):
        if not self.scores_published and self.phase in ("playing", "revealed"):
            return self.scores_snapshot.get(entity, 0)
        return self.scores.get(entity, 0)

    def _display_player_score(self, player_id):
        if not self.scores_published and self.phase in ("playing", "revealed"):
            return self.player_scores_snapshot.get(player_id, 0)
        return self.player_scores.get(player_id, 0)

    def leaderboard(self):
        if self.mode == "team":
            rows = [{"entity_id": t["id"], "name": t["name"],
                     "color": t.get("color"), "color_hex": t.get("color_hex"),
                     "color_label": t.get("color_label"),
                     "score": self._display_score(t["id"])} for t in self.teams]
        else:
            rows = [{"entity_id": p["id"], "name": p["nickname"],
                     "color": None, "color_hex": None, "color_label": None,
                     "score": self._display_score(p["id"])}
                    for p in self.players.values()]
        return sorted(rows, key=lambda r: -r["score"])

    def player_leaderboard(self, real=False):
        rows = []
        for player in self.players.values():
            team = next((t for t in self.teams
                         if t["id"] == player["team_id"]), None)
            stats = self.player_stats.get(player["id"], {})
            rows.append({
                "player_id": player["id"], "nickname": player["nickname"],
                "avatar": player.get("avatar"),
                "avatar_emoji": AVATAR_BY_ID.get(player.get("avatar"), {}).get("emoji", "🐾"),
                "avatar_bg": AVATAR_BY_ID.get(player.get("avatar"), {}).get("bg", "#888"),
                "team_id": player["team_id"],
                "virtual": bool(player.get("virtual")),
                "team_name": team["name"] if team else None,
                "color": team.get("color") if team else None,
                "color_hex": team.get("color_hex") if team else None,
                "color_label": team.get("color_label") if team else None,
                "score": self.player_scores.get(player["id"], 0) if real else self._display_player_score(player["id"]),
                "round_score": self.player_round_scores.get(player["id"], 0),
                "correct_count": stats.get("correct", 0),
                "wrong_count": stats.get("wrong", 0),
                "best_reaction_ms": stats.get("best_reaction_ms"),
                "best_question_id": stats.get("best_question_id"),
                "best_question_answer": stats.get("best_question_answer"),
            })
        return sorted(rows, key=lambda r: (-r["score"], -r["round_score"],
                                           r["nickname"]))

    def settlement(self):
        """回合結算/最終結算：隊總分對照＋各隊成員個人分＋個人排名。"""
        players = self.player_leaderboard()
        teams = []
        for team in self.teams:
            teams.append({
                "entity_id": team["id"], "name": team["name"],
                "color": team.get("color"), "color_hex": team.get("color_hex"),
                "color_label": team.get("color_label"),
                "score": self.scores.get(team["id"], 0),
                "round_score": self.team_round_scores.get(team["id"], 0),
                "members": [r for r in players if r["team_id"] == team["id"]],
            })
        return {"round": self.settlement_round, "teams": teams,
                "players": players, "awards": self.awards(players)}

    def awards(self, players=None):
        """三獎：MVP 個人最高分、搶答王最快答對反應、菜逼八個人最低分。

        同分/同秒並列同時列出；無玩家或無答對紀錄時對應獎項為空清單。
        """
        players = players if players is not None \
            else self.player_leaderboard(real=True)
        if not players:
            return {"mvp": [], "fastest": [], "lowest": []}
        top = max(r["score"] for r in players)
        bottom = min(r["score"] for r in players)
        reacted = [r for r in players if r.get("best_reaction_ms") is not None]
        fastest_ms = min((r["best_reaction_ms"] for r in reacted),
                         default=None)
        return {
            "mvp": [r for r in players if r["score"] == top],
            "fastest": [r for r in reacted
                        if r["best_reaction_ms"] == fastest_ms],
            "lowest": [r for r in players if r["score"] == bottom],
        }

    def _add_points(self, entity, player_id, delta):
        team_ids = [t["id"] for t in self.teams] if self.mode == "team" \
            else list(self.players)
        prev_team = {i: self.scores.get(i, 0) for i in team_ids}
        prev_player = {i: self.player_scores.get(i, 0)
                       for i in self.players}
        self.scores[entity] = self.scores.get(entity, 0) + delta
        self.team_round_scores[entity] = \
            self.team_round_scores.get(entity, 0) + delta
        if player_id:
            self.player_scores[player_id] = \
                self.player_scores.get(player_id, 0) + delta
            self.player_round_scores[player_id] = \
                self.player_round_scores.get(player_id, 0) + delta
        if delta:
            event = overtake_event(
                prev_team, {i: self.scores.get(i, 0) for i in team_ids})
            player_event = overtake_event(
                prev_player,
                {i: self.player_scores.get(i, 0) for i in self.players})
            if event or player_event:
                self.overtake_seq += 1
                self.last_overtake = {
                    "seq": self.overtake_seq, "team": event,
                    "player": player_event,
                    "team_name": self.entity_name(event["leader_id"])
                        if event and event.get("leader_id") else None,
                    "player_name": self.players[player_event["leader_id"]]
                        ["nickname"]
                        if player_event and player_event.get("leader_id")
                        in self.players else None,
                }

    def award_value(self, question):
        value = question["points"]
        if question["round"] == 4:
            value *= 2  # 回合 4 雙倍（見 docs/question-bank-plan.md）
        if self.hint_shown:
            value //= 2
        return value

    # -- 玩家 -------------------------------------------------------------
    def join_player(self, room_code, nickname, team_id, avatar=None):
        with self.lock:
            if self.test_mode:
                raise GameError("測試模式中，暫不開放玩家加入（主持人退出測試模式後再加入）", 409)
            if (room_code or "").upper() != self.room_code:
                raise GameError("房間碼不正確", 403)
            nickname = (nickname or "").strip()[:20]
            if not nickname:
                raise GameError("請輸入暱稱")
            if avatar is None:
                avatar = AVATARS[0]["id"]
            if avatar not in AVATAR_BY_ID:
                raise GameError("頭像不正確，請從 15 個動物頭像中選一個")
            if self.mode == "team":
                if team_id not in {t["id"] for t in self.teams}:
                    raise GameError("請選擇隊伍")
            else:
                team_id = None
            self.player_seq += 1
            player = {
                "id": f"player-{self.player_seq}",
                "token": secrets.token_urlsafe(24),
                "nickname": nickname,
                "avatar": avatar,
                "team_id": team_id,
                "joined_at": time.time(),
            }
            self.players[player["id"]] = player
            self.broadcast()
            return player

    def player_by_token(self, token):
        for player in self.players.values():
            if token and secrets.compare_digest(player["token"], token):
                return player
        return None

    def answer_format(self, q=None):
        q = q or self.question
        if self.answer_mode in ("choice", "input"):
            return self.answer_mode
        # 混合：畫面題四選一（好點選），聲音/台詞題輸入（考真功夫）
        return "choice" if q and q["type"] in (
            "drama_clip", "drama_still", "drama_meme") else "input"

    def question_options(self, q=None):
        """四選一選項：正解＋同類答案池抽 3 個干擾項（以題 id 為種子固定順序）。"""
        q = q or self.question
        if not q:
            return []
        group = ("drama" if q["type"].startswith("drama") else "music")
        pool = []
        for bank in self.banks.values():
            for other in bank["questions"]:
                if other["answer"] == q["answer"]:
                    continue
                og = "drama" if other["type"].startswith("drama") else "music"
                if og == group and other["answer"] not in pool:
                    pool.append(other["answer"])
        rng = random.Random(q["id"])
        distractors = rng.sample(pool, min(3, len(pool)))
        options = distractors + [q["answer"]]
        rng.shuffle(options)
        return options

    @staticmethod
    def _norm_answer(text):
        return re.sub(r"[\s《》〈〉「」『』・\-—_.,，。!！?？:：;；()（）]",
                      "", str(text or "")).lower()

    def submit_answer(self, token, text):
        """全員手機作答：開放期間每人送一次（四選一或輸入），送出後鎖定。"""
        with self.lock:
            player = self.player_by_token(token)
            if not player:
                raise GameError("玩家身分無效，請重新加入", 401)
            if self.phase != "playing" or not self.answering_open:
                raise GameError("目前未開放作答", 409)
            if player["id"] in self.submissions:
                raise GameError("你已經作答過了", 409)
            text = str(text or "").strip()[:80]
            if not text:
                raise GameError("答案不能空白")
            q = self.question
            norm = self._norm_answer(text)
            accepted = [q["answer"]] + list(q.get("acceptable_answers") or [])
            match = "none"
            if any(norm == self._norm_answer(a) for a in accepted):
                match = "full"
            elif any(norm and (norm in self._norm_answer(a)
                               or self._norm_answer(a) in norm)
                     for a in accepted):
                match = "partial"
            self.submissions[player["id"]] = {
                "answer": text, "auto_match": match,
                "reaction_ms": int((time.monotonic() - self.open_at) * 1000)
                    if self.open_at else None}
            result = {"submitted": True,
                      "submitted_count": len(self.submissions)}
            if len(self.submissions) >= len(self.players) and self.players:
                self.submissions_visible = True
                self.act_close_answering({})
            self.broadcast()
            return result

    def buzz(self, token):
        """搶答：伺服器收到 POST 的時間為準，第一名鎖定，其餘拒絕。"""
        with self.lock:
            player = self.player_by_token(token)
            if not player:
                raise GameError("玩家身分無效，請重新加入", 401)
            return self._buzz_player(player)

    def _buzz_player(self, player, simulated_reaction_ms=None):
        """搶答核心（真人與測試模式虛擬玩家共用，判定/鎖定規則一致）。

        simulated_reaction_ms 僅測試模式使用：把開放時間回推，模擬反應秒數。
        """
        with self.lock:
            now = time.monotonic()
            if simulated_reaction_ms is not None and self.phase == "playing" \
                    and self.buzz_state in ("closed", "open") and not self.winner:
                # 模擬作答自動視為已開放，並以指定反應時間回推 open_at
                self.buzz_state = "open"
                self.open_at = now - simulated_reaction_ms / 1000
            entity = self.entity_of(player)
            attempt = {"player_id": player["id"], "nickname": player["nickname"],
                       "entity_id": entity, "at": now}
            if self.phase != "playing" or self.buzz_state != "open":
                attempt["result"] = "rejected_not_open"
                self.attempts.append(attempt)
                raise GameError("目前未開放搶答", 409)
            if entity in self.locked_entities:
                attempt["result"] = "rejected_locked"
                self.attempts.append(attempt)
                raise GameError("你的隊伍本題已被鎖定", 409)
            if self.winner is not None:
                attempt["result"] = "rejected_too_late"
                self.attempts.append(attempt)
                raise GameError("已被搶先一步", 409)
            attempt["result"] = "winner"
            self.attempts.append(attempt)
            self.winner = {
                "player_id": player["id"], "nickname": player["nickname"],
                "avatar": player.get("avatar"),
                "avatar_emoji": AVATAR_BY_ID.get(player.get("avatar"), {}).get("emoji", "🐾"),
                "avatar_bg": AVATAR_BY_ID.get(player.get("avatar"), {}).get("bg", "#888"),
                "avatar": player.get("avatar"),
                "avatar_emoji": AVATAR_BY_ID.get(player.get("avatar"), {}).get("emoji", "🐾"),
                "avatar_bg": AVATAR_BY_ID.get(player.get("avatar"), {}).get("bg", "#888"),
                "entity_id": entity, "entity_name": self.entity_name(entity),
                **{f"entity_{k}": v for k, v in self.entity_color(entity).items()},
                "reaction_ms": simulated_reaction_ms
                    if simulated_reaction_ms is not None
                    else int((now - self.open_at) * 1000) if self.open_at
                    else None,
            }
            self.buzz_state = "locked"
            self.message = f"{self.winner['avatar_emoji']} {player['nickname']}（{self.winner['entity_name']}）搶到了！"
            self.broadcast()
            return self.winner

    # -- 主持人操作 ---------------------------------------------------------
    def host_action(self, action, payload):
        with self.lock:
            handler = getattr(self, f"act_{action}", None)
            if handler is None:
                raise GameError(f"未知操作 {action}")
            result = handler(payload or {})
            self.broadcast()
            return result or {}

    def act_select_bank(self, p):
        if p.get("bank_id") not in self.banks:
            raise GameError("題庫不存在")
        if self.phase != "lobby":
            raise GameError("遊戲進行中不能換題庫，請先重置", 409)
        self.bank_id = p["bank_id"]
        self.reserve_enabled = False

    def act_set_mode(self, p):
        if self.phase != "lobby":
            raise GameError("遊戲進行中不能改模式", 409)
        if p.get("mode") not in ("team", "solo"):
            raise GameError("模式錯誤")
        self.mode = p["mode"]

    def act_set_penalty(self, p):
        if p.get("wrong_penalty") not in ("none", "half", "full"):
            raise GameError("扣分選項錯誤")
        self.wrong_penalty = p["wrong_penalty"]

    def act_set_answer_mode(self, p):
        mode = p.get("answer_mode")
        if mode not in ("mixed", "choice", "input"):
            raise GameError("答題方式不正確")
        self.answer_mode = mode
        return {"answer_mode": mode}

    def act_add_team(self, p):
        raise GameError("本活動固定紅藍兩隊，不能新增隊伍（可改隊名）", 409)

    def act_remove_team(self, p):
        raise GameError("本活動固定紅藍兩隊，不能移除隊伍（可改隊名）", 409)

    def act_rename_team(self, p):
        for team in self.teams:
            if team["id"] == p.get("team_id"):
                team["name"] = (p.get("name") or team["name"]).strip()[:20] or team["name"]

    def act_set_join_ip(self, p):
        ip = (p.get("ip") or "").strip()
        if not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", ip):
            raise GameError("IP 格式錯誤")
        self.join_ip = ip
        return {"join_url": self.join_url()}

    def act_enable_reserve(self, p):
        """一鍵啟用備用加賽題：進行中接在核心題後，已結束則直接接續。"""
        if self.reserve_enabled:
            self.message = "備用加賽題已啟用"
            return
        if not self.reserve_questions():
            raise GameError("本題庫沒有備用加賽題", 409)
        self.reserve_enabled = True
        if self.phase == "finished":
            self.q_index = len(self.core_questions())
            self.player_round_scores = {}
            self.team_round_scores = {}
            self._load_question()
            self.message = "備用加賽開始！"
        elif self.phase == "round_end":
            self.message = "已啟用備用加賽題，按繼續後接續"
        elif self.phase == "lobby":
            self.message = "已啟用備用加賽題（核心題後接續）"
        else:
            self.message = "已啟用備用加賽題，將於核心題後接續"

    def act_start_game(self, p):
        if not self.bank:
            raise GameError("尚未選題庫")
        if self.test_mode:
            self._ensure_virtual_players()
        else:
            self._remove_virtual_players()  # 虛擬玩家絕不進正式局
        self.scores = {}
        self.player_scores = {}
        self.player_round_scores = {}
        self.team_round_scores = {}
        self.player_stats = {}
        self.settlement_round = None
        self.last_overtake = None
        self.q_index = 0
        self._load_question()
        self.message = "遊戲開始！播放線索後開放全員作答"

    def _load_question(self):
        self.phase = "playing"
        self.buzz_state = "closed"
        self.winner = None
        self.locked_entities = set()
        self.attempts = []
        self.hint_shown = False
        self.open_at = None
        self.last_result = None
        self.answering_open = False
        self.submissions = {}
        self.scored = False
        self.submissions_visible = False
        self.scores_published = False
        self.scores_snapshot = dict(self.scores)
        self.player_scores_snapshot = dict(self.player_scores)
        # 每題開始前倒數 3 秒，倒數完影片/題目出現並自動開放作答
        self.question_seq += 1
        seq = self.question_seq
        self.countdown_until = time.monotonic() + 3
        timer = threading.Timer(3.0, self._countdown_done, args=(seq,))
        timer.daemon = True
        timer.start()

    def _countdown_done(self, seq):
        with self.lock:
            if seq != self.question_seq or self.phase != "playing" \
                    or self.scored or self.answering_open:
                return
            self.countdown_until = None
            self.answering_open = True
            self.open_at = time.monotonic()
            self.message = "作答開始！"
            self.broadcast()

    def act_open_buzz(self, p):
        if self.phase != "playing" or not self.question:
            raise GameError("目前沒有進行中的題目", 409)
        if self.winner:
            raise GameError("已有人搶到，請先判定", 409)
        self.buzz_state = "open"
        self.open_at = time.monotonic()
        self.message = "開放搶答！"

    def act_close_buzz(self, p):
        if self.buzz_state == "open":
            self.buzz_state = "closed"
            self.message = "搶答已關閉"

    def act_open_answering(self, p):
        if self.phase != "playing" or not self.question:
            raise GameError("目前沒有進行中的題目", 409)
        if self.scored:
            raise GameError("本題已結算，請進下一題", 409)
        self.countdown_until = None
        self.question_seq += 1
        self.answering_open = True
        self.open_at = time.monotonic()
        self.message = "作答開始！大家在手機回答"

    def act_publish_scores(self, p):
        """主持人按公佈分數：電視分數才更新（含滾動/反超動畫）。"""
        self.scores_published = True
        self.message = "分數公佈！"
        return {"scores_published": True}

    def act_show_submissions(self, p):
        """全員輸入完後，主持人把每個人的回答秀在電視上（結算前先看笑點）。"""
        if self.phase != "playing" or not self.question:
            raise GameError("目前沒有進行中的題目", 409)
        if len(self.submissions) < len(self.players):
            raise GameError(
                f"還有人沒作答（{len(self.submissions)}/{len(self.players)}）", 409)
        self.submissions_visible = True
        self.answering_open = False
        self.message = "全員回答揭曉！"
        return {"submissions_visible": True}

    def act_close_answering(self, p):
        """結束作答並自動結算：答對全分、部分吻合半分、答錯 0 分。
        個人分照給；隊伍分依答對比例給（人數不同也公平）。"""
        if self.phase != "playing" or not self.question or self.scored:
            raise GameError("目前沒有可結算的題目", 409)
        self.answering_open = False
        self.scored = True
        q = self.question
        points = self.award_value(q)
        weights = {"full": 1.0, "partial": 0.5, "none": 0.0}
        team_weight, team_size = {}, {}
        for player in self.players.values():
            entity = self.entity_of(player)
            team_size[entity] = team_size.get(entity, 0) + 1
            sub = self.submissions.get(player["id"])
            weight = weights[sub["auto_match"]] if sub else 0.0
            team_weight[entity] = team_weight.get(entity, 0.0) + weight
            stats = self.player_stats.setdefault(
                player["id"], {"correct": 0, "wrong": 0})
            if sub and weight > 0:
                personal = int(points * weight)
                self.player_scores[player["id"]] = \
                    self.player_scores.get(player["id"], 0) + personal
                self.player_round_scores[player["id"]] = \
                    self.player_round_scores.get(player["id"], 0) + personal
                stats["correct"] += 1
                reaction = sub.get("reaction_ms")
                if sub["auto_match"] == "full" and reaction is not None and (
                        stats.get("best_reaction_ms") is None
                        or reaction < stats["best_reaction_ms"]):
                    stats["best_reaction_ms"] = reaction
                    stats["best_question_id"] = q["id"]
                    stats["best_question_answer"] = q["answer"]
            elif sub:
                stats["wrong"] += 1
        deltas = {}
        for entity, size in team_size.items():
            delta = int(round(points * team_weight.get(entity, 0.0) / size)) \
                if size else 0
            deltas[entity] = delta
            if delta:
                self._add_points(entity, None, delta)
        correct = sum(1 for sub in self.submissions.values()
                      if sub["auto_match"] != "none")
        self.last_result = {"type": "scored", "correct_count": correct,
                            "submitted_count": len(self.submissions),
                            "team_deltas": deltas}
        self.phase = "revealed"
        self.message = f"結算完成：{correct}/{len(self.submissions)} 人答對"
        return self.last_result

    def act_show_hint(self, p):
        self.hint_shown = True
        self.message = "已顯示提示（本題得分減半）"

    def act_judge_correct(self, p):
        question = self._require_winner()
        award = self.award_value(question)
        if p.get("fraction") == "half":
            award //= 2
        entity = self.winner["entity_id"]
        self._add_points(entity, self.winner["player_id"], award)
        stats = self.player_stats.setdefault(
            self.winner["player_id"], {"correct": 0, "wrong": 0})
        stats["correct"] += 1
        reaction = self.winner.get("reaction_ms")
        if reaction is not None and (
                stats.get("best_reaction_ms") is None
                or reaction < stats["best_reaction_ms"]):
            stats["best_reaction_ms"] = reaction
            stats["best_question_id"] = question["id"]
            stats["best_question_answer"] = question["answer"]
        self.last_result = {"type": "correct", "entity_name": self.winner["entity_name"],
                            "entity_color": self.winner.get("entity_color"),
                            "entity_color_hex": self.winner.get("entity_color_hex"),
                            "points_delta": award}
        self.scores_published = True
        self.message = f"答對！{self.winner['entity_name']} +{award} 分"
        self.phase = "revealed"
        self.buzz_state = "closed"
        self.winner = None

    def act_judge_wrong(self, p):
        question = self._require_winner()
        entity = self.winner["entity_id"]
        penalty = {"none": 0, "half": self.award_value(question) // 2,
                   "full": self.award_value(question)}[self.wrong_penalty]
        if penalty:
            self._add_points(entity, self.winner["player_id"], -penalty)
        stats = self.player_stats.setdefault(
            self.winner["player_id"], {"correct": 0, "wrong": 0})
        stats["wrong"] += 1
        self.locked_entities.add(entity)
        self.scores_published = True
        self.last_result = {"type": "wrong", "entity_name": self.winner["entity_name"],
                            "entity_color": self.winner.get("entity_color"),
                            "entity_color_hex": self.winner.get("entity_color_hex"),
                            "points_delta": -penalty}
        self.message = (f"答錯！{self.winner['entity_name']}"
                        + (f" -{penalty} 分，" if penalty else "，")
                        + "本題鎖定，其餘重新開放搶答")
        self.winner = None
        # 還有未鎖定的參賽單位才重新開放
        entities = ({t["id"] for t in self.teams} if self.mode == "team"
                    else {pl["id"] for pl in self.players.values()})
        if entities - self.locked_entities:
            self.buzz_state = "open"
            self.open_at = time.monotonic()
        else:
            self.buzz_state = "closed"
            self.message += "（全員已鎖定，請揭曉答案）"

    def _require_winner(self):
        if self.phase != "playing" or not self.winner or not self.question:
            raise GameError("目前沒有等待判定的搶答者", 409)
        return self.question

    def act_reveal(self, p):
        if self.phase != "playing" or not self.question:
            raise GameError("目前沒有可揭曉的題目", 409)
        self.phase = "revealed"
        self.buzz_state = "closed"
        self.winner = None
        self.message = "答案揭曉"

    def act_next_question(self, p):
        if self.phase not in ("playing", "revealed"):
            raise GameError("遊戲尚未開始", 409)
        questions = self.active_questions()
        current = questions[self.q_index]
        nxt = questions[self.q_index + 1] \
            if self.q_index + 1 < len(questions) else None
        # 回合最後一題結束（下一題不同回合，或核心題結束待備用）→ 先結算
        if nxt is None or nxt["round"] != current["round"]:
            self.settlement_round = current["round"]
            self.phase = "round_end"
            self.buzz_state = "closed"
            self.winner = None
            self.message = f"回合 {current['round']} 結算"
            return
        self.q_index += 1
        self._load_question()
        self.message = f"第 {self.q_index + 1} 題"

    def act_continue_round(self, p):
        """回合結算後主持人按繼續：進下一回合，或結束/接備用加賽。"""
        if self.phase != "round_end":
            raise GameError("目前不在回合結算", 409)
        questions = self.active_questions()
        if self.q_index + 1 >= len(questions):
            self.phase = "finished"
            self.buzz_state = "closed"
            self.message = "遊戲結束！"
            return
        self.q_index += 1
        # 新回合：重置本回合個人/隊伍分（累計保留）
        self.player_round_scores = {}
        self.team_round_scores = {}
        self.settlement_round = None
        self._load_question()
        self.message = f"回合 {self.question['round']} 開始！"

    def act_adjust_score(self, p):
        entity = p.get("entity_id")
        delta = p.get("delta")
        if not isinstance(delta, int) or abs(delta) > 10000:
            raise GameError("分數調整值錯誤")
        valid = ({t["id"] for t in self.teams} if self.mode == "team"
                 else {pl["id"] for pl in self.players.values()})
        if entity not in valid:
            raise GameError("找不到該隊伍／玩家")
        # 手動修正隊分預設不歸個人；帶 player_id 時同步歸屬該成員，
        # 個人模式 entity 本身即玩家，自動歸屬。
        player_id = p.get("player_id")
        if player_id is not None and player_id not in self.players:
            raise GameError("找不到該玩家")
        if self.mode == "solo" and player_id is None:
            player_id = entity
        self._add_points(entity, player_id, delta)
        who = (self.players[player_id]["nickname"] if player_id
               else self.entity_name(entity))
        self.message = f"主持人修正分數：{who} {delta:+d}"

    def act_kick_player(self, p):
        self.players.pop(p.get("player_id"), None)

    # -- 主持人單人測試模式 -------------------------------------------------
    # 不需真人掃 QR：自動建立紅藍各 2 名虛擬玩家，主持人一鍵模擬作答，
    # 用既有判答/計分/結算/頒獎流程完整走完；退出即清除虛擬玩家與分數。
    VIRTUAL_PLAYERS = (
        ("紅隊測試員A", "team-1", "fox"), ("紅隊測試員B", "team-1", "pig"),
        ("藍隊測試員A", "team-2", "owl"), ("藍隊測試員B", "team-2", "frog"),
    )

    def _ensure_virtual_players(self):
        existing = {pl["nickname"] for pl in self.players.values()
                    if pl.get("virtual")}
        for nickname, team_id, avatar in self.VIRTUAL_PLAYERS:
            if nickname in existing:
                continue
            self.player_seq += 1
            pid = f"player-{self.player_seq}"
            self.players[pid] = {
                "id": pid, "token": secrets.token_urlsafe(24),
                "nickname": nickname, "avatar": avatar,
                "team_id": team_id, "joined_at": time.time(),
                "virtual": True,
            }

    def _remove_virtual_players(self):
        self.players = {pid: pl for pid, pl in self.players.items()
                        if not pl.get("virtual")}

    def _require_test_mode(self):
        if not self.test_mode:
            raise GameError("此操作僅限測試模式（請先按「🧪 測試模式」）", 409)

    def act_start_test_mode(self, p):
        """進入測試模式並直接開始：可帶 bank_id，預設用目前選的題庫。"""
        if p.get("bank_id") is not None:
            if p["bank_id"] not in self.banks:
                raise GameError("題庫不存在")
            self.bank_id = p["bank_id"]
        if not self.bank:
            raise GameError("尚未選題庫")
        self.test_mode = True
        self.mode = "team"
        self.reserve_enabled = False
        self._ensure_virtual_players()
        self.act_start_game({})
        self.message = "🧪 測試模式：虛擬玩家已就位，主持人單人測試中"
        return {"test_mode": True}

    def act_exit_test_mode(self, p):
        """退出測試模式：清除虛擬玩家與測試分數，回到正式大廳。"""
        self._require_test_mode()
        bank_id, join_ip = self.bank_id, self.join_ip
        real_players = {pid: pl for pid, pl in self.players.items()
                        if not pl.get("virtual")}
        teams, team_seq = self.teams, self.team_seq
        self.reset_all()  # test_mode=False、分數/統計全清、phase=lobby
        self.players, self.bank_id, self.join_ip = real_players, bank_id, join_ip
        self.teams, self.team_seq = teams, team_seq
        self.player_seq = max(
            [int(pid.split("-")[1]) for pid in real_players] or [0])
        self.message = "已退出測試模式，回到大廳（測試分數已清除）"
        return {"test_mode": False}

    def act_test_buzz(self, p):
        """模擬某隊（或指定虛擬成員）搶答；未開放時自動開放。

        reaction_ms 可指定模擬反應時間，未指定隨機 0.8–3.5 秒。
        同隊多次模擬會輪流派不同成員，方便測個人排名/獎項。
        """
        self._require_test_mode()
        if self.phase != "playing" or not self.question:
            raise GameError("目前沒有進行中的題目", 409)
        if self.winner:
            raise GameError("已有人搶到，請先判定", 409)
        reaction = p.get("reaction_ms")
        if reaction is None:
            reaction = random.randint(800, 3500)
        if not isinstance(reaction, int) or not 0 <= reaction <= 60000:
            raise GameError("模擬反應時間錯誤（0–60000 ms）")
        player = None
        if p.get("player_id"):
            player = self.players.get(p["player_id"])
            if not player or not player.get("virtual"):
                raise GameError("找不到該虛擬玩家")
        else:
            team_id = p.get("team_id")
            members = [pl for pl in self.players.values()
                       if pl.get("virtual") and pl["team_id"] == team_id]
            if not members:
                raise GameError("請指定 team-1（紅隊）或 team-2（藍隊）")
            members.sort(key=lambda pl: pl["nickname"])
            count = self.test_buzz_counts.get(team_id, 0)
            player = members[count % len(members)]
            self.test_buzz_counts[team_id] = count + 1
        return self._buzz_player(player, simulated_reaction_ms=reaction)

    def act_test_answer_all(self, p):
        """測試模式：虛擬玩家全員模擬作答（隨機答對/答錯）。"""
        self._require_test_mode()
        if self.phase != "playing" or not self.question:
            raise GameError("目前沒有進行中的題目", 409)
        if not self.answering_open:
            self.act_open_answering({})
        rng = random.Random()
        for player in list(self.players.values()):
            if player["id"] in self.submissions:
                continue
            answer = self.question["answer"] if rng.random() < 0.6 \
                else rng.choice(self.question_options())
            self.submissions[player["id"]] = {
                "answer": answer,
                "auto_match": "full" if answer == self.question["answer"]
                              else "none",
                "reaction_ms": rng.randint(800, 6000)}
        self.submissions_visible = True
        self.act_close_answering({})
        return {"submitted_count": len(self.submissions)}

    def act_test_jump(self, p):
        """快速跳題：index（0 起）/ question_id / round 三選一。

        跳到備用題（round 5）會自動啟用備用加賽；逐題檢查媒體與遮蔽用。
        """
        self._require_test_mode()
        if not self.bank:
            raise GameError("尚未選題庫")
        all_q = self.core_questions() + self.reserve_questions()
        index = None
        if p.get("question_id"):
            index = next((i for i, q in enumerate(all_q)
                          if q["id"] == p["question_id"]), None)
            if index is None:
                raise GameError("找不到該題目 id")
        elif p.get("round") is not None:
            index = next((i for i, q in enumerate(all_q)
                          if q["round"] == p["round"]), None)
            if index is None:
                raise GameError("找不到該回合")
        elif isinstance(p.get("index"), int):
            index = p["index"]
            if not 0 <= index < len(all_q):
                raise GameError(f"題號超出範圍（0–{len(all_q) - 1}）")
        else:
            raise GameError("請指定 index、question_id 或 round")
        if index >= len(self.core_questions()):
            self.reserve_enabled = True
        self.q_index = index
        self._load_question()
        q = self.question
        downloaded = bool(local_media_name(q["id"]))
        self.message = (f"🧪 已跳到第 {index + 1} 題（{q['id']}），"
                        + ("媒體已下載" if downloaded
                           else "媒體尚未下載"))
        return {"question_index": index, "question_id": q["id"],
                "media_downloaded": downloaded}

    def act_test_jump_settlement(self, p):
        """直接跳回合結算（只列隊分與個人分，不公布獎項）。"""
        self._require_test_mode()
        round_no = p.get("round")
        if round_no is None:
            q = self.question
            round_no = q["round"] if q else (self.settlement_round or 1)
        self.settlement_round = round_no
        self.phase = "round_end"
        self.buzz_state = "closed"
        self.winner = None
        self.message = f"🧪 測試：回合 {round_no} 結算"
        return {"settlement_round": round_no}

    def act_test_jump_awards(self, p):
        """直接跳最終結算頒獎（MVP/搶答王/菜逼八）。"""
        self._require_test_mode()
        self.phase = "finished"
        self.buzz_state = "closed"
        self.winner = None
        self.message = "🧪 測試：最終結算頒獎"
        return {"phase": "finished"}


    def act_finish(self, p):
        self.phase = "finished"
        self.buzz_state = "closed"
        self.message = "遊戲結束！"

    def act_reset(self, p):
        # 重置一併退出測試模式：只保留真人玩家，虛擬玩家與測試分數清除
        players = {pid: pl for pid, pl in self.players.items()
                   if not pl.get("virtual")}
        bank_id, mode = self.bank_id, self.mode
        teams, team_seq = self.teams, self.team_seq
        join_ip = self.join_ip
        self.reset_all()
        self.players, self.bank_id, self.mode = players, bank_id, mode
        self.teams, self.team_seq, self.join_ip = teams, team_seq, join_ip
        self.player_seq = max(
            [int(pid.split("-")[1]) for pid in players] or [0])
        self.message = "已重置，回到大廳"

    # -- payload 組裝（玩家白名單，見 data/schema.md） ------------------------
    def _public_question(self):
        q = self.question
        if not q:
            return None
        return {
            "question_id": q["id"], "round": q["round"],
            "reserve": bool(q.get("reserve")), "type": q["type"],
            "type_label": TYPE_LABELS.get(q["type"], q["type"]),
            "prompt": q["prompt"], "points": self.award_value(q),
            "difficulty": q["difficulty"],
            "answer_parts": q["realtime"]["answer_parts"],
            "buzz_enabled": q["realtime"]["buzz_enabled"],
        }

    def _common_state(self):
        state = {
            "room_code": self.room_code,
            "test_mode": self.test_mode,
            "phase": self.phase,
            "mode": self.mode,
            "bank_id": self.bank_id,
            "bank_title": self.bank["title"] if self.bank else None,
            "question_index": self.q_index,
            "question_total": len(self.active_questions()),
            "core_question_total": len(self.core_questions()),
            "reserve_question_total": len(self.reserve_questions()),
            "reserve_enabled": self.reserve_enabled,
            "reserve_available": bool(self.reserve_questions())
                and not self.reserve_enabled,
            "buzz_state": self.buzz_state, "answer_mode": self.answer_mode,
            "answer_format": self.answer_format(),
            "answering_open": self.answering_open,
            "submitted_count": len(self.submissions),
            "scored": self.scored, "submissions_visible": self.submissions_visible,
            "scores_published": self.scores_published,
            "countdown_seconds": max(0.0, self.countdown_until - time.monotonic())
                if self.countdown_until else 0,
            "winner": self.winner,
            "locked_entities": sorted(self.locked_entities),
            "teams": self.teams,
            "players": [{"id": p["id"], "nickname": p["nickname"],
                         "avatar": p.get("avatar"),
                         "avatar_emoji": AVATAR_BY_ID.get(p.get("avatar"), {}).get("emoji", "🐾"),
                         "avatar_bg": AVATAR_BY_ID.get(p.get("avatar"), {}).get("bg", "#888"),
                         "virtual": bool(p.get("virtual")),
                         "team_id": p["team_id"]} for p in self.players.values()],
            "avatars": AVATARS,
            "player_count": len(self.players),
            "leaderboard": self.leaderboard(),
            "player_leaderboard": self.player_leaderboard(),
            "settlement": self.settlement()
                if self.phase in ("round_end", "finished") else None,
            "settlement_round": self.settlement_round,
            "last_overtake": self.last_overtake,
            "awards": self.awards(),
            "message": self.message,
            "last_result": self.last_result,
            "question": self._public_question(),
            "revealed_answer": None,
        }
        if self.phase == "revealed" and self.bank:
            questions = self.active_questions()
            idx = min(self.q_index, len(questions) - 1)
            state["revealed_answer"] = questions[idx]["answer"]
        return state

    def player_state(self, token):
        with self.lock:
            state = self._common_state()
            # 手機不顯示分數：排行榜/結算/獎項只在電視（主持人畫面）
            state["leaderboard"] = []
            state["player_leaderboard"] = []
            state["settlement"] = None
            state["awards"] = None
            player = self.player_by_token(token)
            if player:
                entity = self.entity_of(player)
                state["me"] = {
                    "player_id": player["id"], "nickname": player["nickname"],
                "avatar": player.get("avatar"),
                "avatar_emoji": AVATAR_BY_ID.get(player.get("avatar"), {}).get("emoji", "🐾"),
                "avatar_bg": AVATAR_BY_ID.get(player.get("avatar"), {}).get("bg", "#888"),
                    "team_id": player["team_id"], "entity_id": entity,
                    "entity_name": self.entity_name(entity),
                    **{f"entity_{k}": v
                       for k, v in self.entity_color(entity).items()},
                    "submitted": player["id"] in self.submissions,
                    "locked": entity in self.locked_entities,
                    "is_winner": bool(self.winner and
                                      self.winner["player_id"] == player["id"]),
                    "options": self.question_options()
                        if self.answering_open
                        and self.answer_format() == "choice" else [],
                }
            else:
                state["me"] = None
            return state

    def _test_question_list(self):
        """測試模式跳題清單（主持人專用）：含每題媒體下載狀態與下載指令。"""
        rows = []
        all_q = self.core_questions() + self.reserve_questions()
        for i, q in enumerate(all_q):
            downloaded = bool(local_media_name(q["id"]))
            rows.append({
                "index": i, "id": q["id"], "round": q["round"],
                "reserve": bool(q.get("reserve")), "type": q["type"],
                "type_label": TYPE_LABELS.get(q["type"], q["type"]),
                "media_downloaded": downloaded,
                "download_command":
                    f"python3 scripts/download_media.py --only {q['id']}",
            })
        return rows

    def host_state(self):
        with self.lock:
            state = self._common_state()
            state["submissions"] = [
                {"nickname": self.players[pid]["nickname"],
                 "entity_name": self.entity_name(
                     self.entity_of(self.players[pid])),
                 "answer": sub["answer"], "auto_match": sub["auto_match"],
                 "reaction_ms": sub.get("reaction_ms")}
                for pid, sub in self.submissions.items()
                if pid in self.players] if (self.scored or self.submissions_visible) else []
            q = self.question
            state.update({
                "banks": [{"bank_id": b["bank_id"], "title": b["title"],
                           "question_count": b["question_count"],
                           "core_question_count": b.get("core_question_count"),
                           "reserve_question_count":
                               b.get("reserve_question_count", 0)}
                          for b in self.banks.values()],
                "wrong_penalty": self.wrong_penalty,
                "join_url": self.join_url(),
                "join_ip": self.join_ip,
                "ip_candidates": lan_ip_candidates(),
                "hint_shown": self.hint_shown,
                "test_questions": self._test_question_list()
                    if self.test_mode else [],
                "attempts": [
                    {k: a[k] for k in ("nickname", "entity_id", "result")}
                    for a in self.attempts],
                "host_question": None,
            })
            if q:
                state["host_question"] = {
                    "id": q["id"], "round": q["round"],
                    "reserve": bool(q.get("reserve")), "type": q["type"],
                    "type_label": TYPE_LABELS.get(q["type"], q["type"]),
                    "prompt": q["prompt"], "clue_text": q["clue_text"],
                    "media": {**q["media"],
                              "local_name": local_media_name(q["id"]),
                              "local_version": local_media_version(q["id"]),
                              "local_reveal_version":
                                  local_media_version(q["id"], reveal=True),
                              "local_reveal_name":
                                  local_media_name(q["id"], reveal=True)},
                    "media_status": q["media_status"],
                    "answer": q["answer"],
                    "acceptable_answers": q["acceptable_answers"],
                    "hint": q["hint"], "points": q["points"],
                    "award_value": self.award_value(q),
                    "difficulty": q["difficulty"], "year": q["year"],
                    "host_tip": HOST_TIPS.get(q["type"], ""),
                    "answer_parts": q["realtime"]["answer_parts"],
                }
            return state

    # -- SSE 廣播 -----------------------------------------------------------
    def subscribe(self, role, token):
        q = queue.Queue(maxsize=50)
        with self.lock:
            self.subscribers.append((q, role, token))
        return q

    def unsubscribe(self, q):
        with self.lock:
            self.subscribers = [s for s in self.subscribers if s[0] is not q]

    def broadcast(self):
        # 呼叫端已持有 lock（RLock）；逐一組裝個人化 payload
        dead = []
        for q, role, token in list(self.subscribers):
            try:
                payload = (self.host_state() if role == "host"
                           else self.player_state(token))
                q.put_nowait(payload)
            except queue.Full:
                dead.append(q)
        for q in dead:
            self.unsubscribe(q)


# ----------------------------------------------------------------- HTTP ---

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def game(self):
        return self.server.game

    def log_message(self, fmt, *args):  # 保持主控台乾淨
        pass

    def _send(self, status, body, content_type="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _error(self, exc):
        status = exc.status if isinstance(exc, GameError) else 500
        self._send(status, {"ok": False, "error": str(exc)})

    def _host_authorized(self, params, body=None):
        token = (params.get("token", [None])[0]
                 or self.headers.get("X-Host-Token")
                 or (body or {}).get("token"))
        return bool(token) and secrets.compare_digest(token, self.server.host_token)

    def _read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw.decode("utf-8") or "{}")

    def _send_media_cache(self, name):
        # 只允許 media/ 下的單一檔名，防路徑穿越；僅主持人 token 可讀，
        # 玩家裝置拿不到媒體檔（答案保密）。
        if ".." in name or not re.fullmatch(
                r"(?:(?:audio-only|video-masked|stills-masked|reveal)/)?"
                r"[\w-]+\.[\w]+", name):
            raise GameError("not found", 404)
        target = MEDIA_DIR / name
        if target.suffix.lower() not in MEDIA_EXTS or not target.is_file():
            raise GameError("not found", 404)
        data = target.read_bytes()
        ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
        start, end, status = 0, len(data) - 1, 200
        range_header = self.headers.get("Range", "")
        match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
        if match and (match.group(1) or match.group(2)):
            if match.group(1):
                start = int(match.group(1))
            if match.group(2):
                end = min(int(match.group(2)), end)
            if start > end:
                raise GameError("range not satisfiable", 416)
            status = 206
        body = data[start:end + 1]
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range",
                             f"bytes {start}-{end}/{len(data)}")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)
        path = parsed.path
        try:
            if path == "/":
                self._send(200, LANDING_HTML, "text/html; charset=utf-8")
            elif path == "/host":
                self._send(200, HOST_HTML, "text/html; charset=utf-8")
            elif path == "/join":
                self._send(200, PLAYER_HTML, "text/html; charset=utf-8")
            elif path == "/api/lobby":
                room = params.get("room", [""])[0].upper()
                if room != self.game.room_code:
                    raise GameError("房間碼不正確", 403)
                with self.game.lock:
                    self._send(200, {"ok": True, "room_code": room,
                                     "mode": self.game.mode,
                                     "teams": self.game.teams,
                                     "avatars": AVATARS,
                                     "bank_title": self.game.bank["title"]
                                     if self.game.bank else None,
                                     "phase": self.game.phase})
            elif path == "/api/state":
                role = params.get("role", ["player"])[0]
                if role == "host":
                    if not self._host_authorized(params):
                        raise GameError("主持人權限不足", 401)
                    self._send(200, {"ok": True, "state": self.game.host_state()})
                else:
                    token = params.get("token", [None])[0]
                    self._send(200, {"ok": True,
                                     "state": self.game.player_state(token)})
            elif path == "/api/join-url":
                if not self._host_authorized(params):
                    raise GameError("主持人權限不足", 401)
                self._send(200, {"ok": True, "join_url": self.game.join_url(),
                                 "room_code": self.game.room_code,
                                 "join_ip": self.game.join_ip,
                                 "ip_candidates": lan_ip_candidates()})
            elif path == "/api/qr.svg":
                if not self._host_authorized(params):
                    raise GameError("主持人權限不足", 401)
                self._send(200, qr_svg(self.game.join_url()),
                           "image/svg+xml; charset=utf-8")
            elif path.startswith("/media-cache/"):
                if not self._host_authorized(params):
                    raise GameError("主持人權限不足", 401)
                self._send_media_cache(path[len("/media-cache/"):])
            elif path == "/api/events":
                self._events(params)
            else:
                self._send(404, {"ok": False, "error": "not found"})
        except (GameError, ValueError) as exc:
            self._error(exc)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _events(self, params):
        role = params.get("role", ["player"])[0]
        token = params.get("token", [None])[0]
        if role == "host" and not self._host_authorized(params):
            raise GameError("主持人權限不足", 401)
        q = self.game.subscribe(role, token)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            initial = (self.game.host_state() if role == "host"
                       else self.game.player_state(token))
            self._sse_send(initial)
            while True:
                try:
                    payload = q.get(timeout=15)
                    self._sse_send(payload)
                except queue.Empty:
                    self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self.game.unsubscribe(q)

    def _sse_send(self, payload):
        data = json.dumps(payload, ensure_ascii=False)
        self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
        self.wfile.flush()

    def do_POST(self):
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)
        try:
            body = self._read_json()
            if parsed.path == "/api/player/join":
                player = self.game.join_player(
                    body.get("room_code"), body.get("nickname"),
                    body.get("team_id"), body.get("avatar"))
                self._send(200, {"ok": True, "player_id": player["id"],
                                 "player_token": player["token"],
                                 "state": self.game.player_state(player["token"])})
            elif parsed.path == "/api/player/buzz":
                winner = self.game.buzz(body.get("player_token"))
                self._send(200, {"ok": True, "winner": winner})
            elif parsed.path == "/api/player/answer":
                result = self.game.submit_answer(
                    body.get("player_token"), body.get("answer"))
                self._send(200, {"ok": True, **result})
            elif parsed.path == "/api/host/action":
                if not self._host_authorized(params, body):
                    raise GameError("主持人權限不足", 401)
                result = self.game.host_action(body.get("action"), body)
                self._send(200, {"ok": True, "result": result,
                                 "state": self.game.host_state()})
            else:
                self._send(404, {"ok": False, "error": "not found"})
        except (GameError, ValueError, json.JSONDecodeError) as exc:
            self._error(exc if isinstance(exc, GameError)
                        else GameError(str(exc)))
        except (BrokenPipeError, ConnectionResetError):
            pass


def make_server(bind="0.0.0.0", port=8765, host_token=None, room_code=None):
    game = Game(load_banks(), room_code=room_code, port=port)
    httpd = QuietThreadingHTTPServer((bind, port), Handler)
    httpd.game = game
    httpd.host_token = host_token or secrets.token_urlsafe(18)
    game.port = httpd.server_address[1]
    return httpd


def main():
    import sys
    sys.stdout.reconfigure(line_buffering=True)
    parser = argparse.ArgumentParser(description="跨年同樂活動本機 Wi-Fi 搶答伺服器")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--bind", default="0.0.0.0")
    parser.add_argument("--new-token", action="store_true",
                        help="換新的主持人連結 token（舊連結失效）")
    args = parser.parse_args()
    httpd = make_server(bind=args.bind, port=args.port,
                        host_token=load_or_create_host_token(args.new_token))
    game = httpd.game
    print("🎉 跨年同樂活動伺服器已啟動（主持人與玩家請連同一個 Wi-Fi）", flush=True)
    print(f"   房間碼：{game.room_code}")
    print(f"   主持人頁（投影用，勿分享此連結）："
          f"http://127.0.0.1:{game.port}/host?token={httpd.host_token}")
    for ip in lan_ip_candidates() or ["127.0.0.1"]:
        print(f"   玩家加入（區網）：http://{ip}:{game.port}/join?room={game.room_code}")
    print("   主持人頁大廳會顯示 QR code，玩家掃描即可加入。Ctrl+C 結束。")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n伺服器已結束。")


# ----------------------------------------------------------------- 頁面 ---

_CSS = """
:root{--bg:#060b26;--card:#101a42;--ink:#fff8e7;--muted:#c3cdf5;--accent:#ffb020;
--gold:#ffd166;--gold2:#ff9e2c;--good:#2ecc71;--bad:#ff5a5a;--line:#46539c}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;font-family:system-ui,"Noto Sans TC",sans-serif;color:var(--ink);
background:
 radial-gradient(560px 380px at 8% -6%,rgba(255,70,70,.34),transparent 62%),
 radial-gradient(620px 420px at 96% -8%,rgba(30,136,229,.40),transparent 62%),
 radial-gradient(760px 460px at 50% -18%,rgba(255,209,102,.30),transparent 60%),
 linear-gradient(180deg,#050a24 0%,#0a1440 46%,#131b52 78%,#1a1450 100%);
background-attachment:fixed;overflow-x:hidden}
body::before{content:"";position:fixed;inset:0;z-index:0;pointer-events:none;opacity:.9;
background-image:
 radial-gradient(2px 2px at 12% 18%,#fff 50%,transparent 51%),
 radial-gradient(1.6px 1.6px at 28% 8%,#ffe9a8 50%,transparent 51%),
 radial-gradient(2px 2px at 44% 22%,#fff 50%,transparent 51%),
 radial-gradient(1.6px 1.6px at 63% 12%,#ffd166 50%,transparent 51%),
 radial-gradient(2.2px 2.2px at 78% 26%,#fff 50%,transparent 51%),
 radial-gradient(1.6px 1.6px at 90% 14%,#ffe9a8 50%,transparent 51%),
 radial-gradient(1.4px 1.4px at 20% 42%,#fff 50%,transparent 51%),
 radial-gradient(1.4px 1.4px at 86% 48%,#fff 50%,transparent 51%),
 radial-gradient(1.8px 1.8px at 55% 36%,#ffd166 50%,transparent 51%);
animation:twinkle 3.2s ease-in-out infinite alternate}
body::after{content:"";position:fixed;left:0;right:0;bottom:0;height:96px;z-index:0;
pointer-events:none;background:#03061a;opacity:.62;
clip-path:polygon(0 100%,0 62%,4% 62%,4% 40%,8% 40%,8% 66%,12% 66%,12% 30%,15% 30%,15% 58%,
19% 58%,19% 44%,24% 44%,24% 70%,28% 70%,28% 24%,31% 24%,31% 52%,36% 52%,36% 38%,41% 38%,
41% 64%,46% 64%,46% 34%,50% 34%,50% 56%,55% 56%,55% 42%,60% 42%,60% 68%,65% 68%,65% 28%,
68% 28%,68% 54%,73% 54%,73% 40%,78% 40%,78% 62%,83% 62%,83% 32%,87% 32%,87% 58%,92% 58%,
92% 46%,96% 46%,96% 66%,100% 66%,100% 100%)}
body>*{position:relative;z-index:1}
#fx{position:fixed;inset:0;z-index:60;pointer-events:none}
@keyframes twinkle{from{opacity:.55}to{opacity:1}}
@keyframes pop{0%{transform:scale(.86);opacity:0}60%{transform:scale(1.045)}100%{transform:scale(1);opacity:1}}
@keyframes buzzpulse{0%{box-shadow:0 0 0 0 rgba(255,209,102,.75),0 14px 34px rgba(0,0,0,.45)}
100%{box-shadow:0 0 0 26px rgba(255,209,102,0),0 14px 34px rgba(0,0,0,.45)}}
@keyframes floaty{0%,100%{transform:translateY(0)}50%{transform:translateY(-5px)}}
.party-title{font-size:clamp(1.9rem,5vw,3.4rem);font-weight:950;letter-spacing:.04em;line-height:1.15;
background:linear-gradient(92deg,#fff3c4 0%,var(--gold) 34%,#fff 52%,var(--gold2) 72%,#ffe9a8 100%);
-webkit-background-clip:text;background-clip:text;color:transparent;
filter:drop-shadow(0 3px 10px rgba(255,158,44,.45))}
.party-sub{color:#dbe4ff;font-weight:700;margin-top:.25rem}
.party-title .title-emoji{background:none;-webkit-background-clip:initial;background-clip:initial;color:#fff;-webkit-text-fill-color:initial;filter:none}
.ny-badge{display:inline-block;margin-top:.45rem;padding:.22em .9em;border:1.5px solid var(--gold);
border-radius:999px;color:var(--gold);font-weight:900;letter-spacing:.14em;
background:rgba(255,176,32,.12);animation:floaty 3.4s ease-in-out infinite}
button{font:inherit;cursor:pointer;border:0;border-radius:.7rem;padding:.72rem 1.25rem;font-weight:850;
background:linear-gradient(180deg,#ffd166,#ff9e2c);color:#2a1800;
box-shadow:0 6px 18px rgba(255,158,44,.35),inset 0 1px 0 #fff8}
button:active{transform:scale(.97)}
button:focus-visible,input:focus-visible,select:focus-visible{outline:3px solid #fff;outline-offset:2px}
button.secondary{background:rgba(16,26,66,.88);color:var(--ink);border:1.5px solid var(--line);
box-shadow:none}
button.good{background:linear-gradient(180deg,#4be38a,#17a34a);color:#04250f;
box-shadow:0 6px 18px rgba(46,204,113,.35)}
button.bad{background:linear-gradient(180deg,#ff7a6b,#e53935);color:#fff;
box-shadow:0 6px 18px rgba(229,57,53,.4)}
button:disabled{opacity:.42;cursor:not-allowed;box-shadow:none}
input,select{font:inherit;padding:.62rem;border-radius:.55rem;border:1.5px solid var(--line);
background:rgba(5,10,36,.85);color:var(--ink)}
.card{background:linear-gradient(165deg,rgba(27,38,96,.92),rgba(10,17,52,.94));
border:1.5px solid rgba(255,209,102,.42);border-radius:1.15rem;padding:1.25rem;
box-shadow:0 16px 42px rgba(0,0,0,.42),inset 0 1px 0 rgba(255,255,255,.14)}
.card h2,.card h3{color:var(--gold);letter-spacing:.03em}
.muted{color:var(--muted)} .big{font-size:clamp(1.6rem,4vw,2.6rem);font-weight:900}
.team-red{--tc:#e53935;--tc2:#ff6b5e}.team-blue{--tc:#1e88e5;--tc2:#42a5f5}
.dot{display:inline-block;width:.8em;height:.8em;border-radius:50%;background:var(--tc,#888);
margin-right:.35em;vertical-align:-.05em;border:2px solid #fffc;box-shadow:0 0 10px var(--tc,#888)}
.chip{display:inline-block;padding:.15em .7em;border-radius:999px;font-weight:900;color:#fff;
background:linear-gradient(180deg,var(--tc2,#777),var(--tc,#555))}
.versus{display:grid;grid-template-columns:1fr auto 1fr;gap:.65rem;align-items:stretch}
.teamcard{border:3px solid var(--tc,#555);border-radius:1.1rem;padding:.85rem;text-align:center;
background:linear-gradient(170deg,color-mix(in srgb,var(--tc,#555) 46%,transparent),
color-mix(in srgb,var(--tc,#555) 14%,rgba(5,10,36,.9)));
box-shadow:0 12px 30px rgba(0,0,0,.4),0 0 22px color-mix(in srgb,var(--tc,#555) 45%,transparent)}
.teamcard .tname{font-weight:950;font-size:1.2rem;text-shadow:0 2px 8px rgba(0,0,0,.6)}
.teamcard .tscore{font-weight:950;font-size:2.7rem;line-height:1.08;color:#fff;
text-shadow:0 3px 0 rgba(0,0,0,.35),0 0 24px rgba(255,209,102,.55)}
.teamcard.leading{border-color:var(--gold);box-shadow:0 0 0 3px var(--gold),
0 0 34px rgba(255,209,102,.65)}
.leadbadge{display:inline-block;background:linear-gradient(180deg,#ffd166,#ff9e2c);color:#2a1800;
font-weight:950;border-radius:999px;padding:.08em .75em;font-size:.85rem}
.vs{align-self:center;font-weight:950;color:#2a1800;background:radial-gradient(circle at 35% 30%,#fff3c4,var(--gold) 58%,var(--gold2));
border-radius:50%;width:2.7rem;height:2.7rem;display:grid;place-items:center;
box-shadow:0 0 24px rgba(255,209,102,.75)}
.winnerbanner{border-radius:1.1rem;padding:1.1rem;color:#fff;border:3px solid var(--gold);
animation:pop .45s ease-out;box-shadow:0 0 36px rgba(255,209,102,.6)}
.clue{text-shadow:0 4px 22px rgba(0,0,0,.65)}
.champion{animation:pop .6s ease-out;color:var(--gold)}
#answerspanel{display:none}
body.show-answers main{grid-template-columns:1.55fr 1fr}
body.show-answers #boardaside{display:none}
body.show-answers #answerspanel{display:block}
#answerspanel .ansrow{font-size:1.3rem;line-height:1.55;padding:.45rem .2rem;
border-bottom:1px solid var(--line)}
body.projector.show-answers main{grid-template-columns:1.55fr 1fr}
body.projector.show-answers #answerspanel{display:block}
.projectorbar{display:none}
body.projector header .row,body.projector #headinfo,body.projector aside,
body.projector .testpanel,body.projector #stage button{display:none!important}
body.projector main{grid-template-columns:1fr;padding:.4rem 1rem;max-width:1500px;margin:0 auto}
body.projector header{padding:.4rem 1.2rem}
body.projector .party-title{font-size:1.5rem}
body.projector #mediabox video,body.projector #mediabox img{width:100%;max-height:66vh;object-fit:contain;background:#000;border-radius:1rem}
body.projector #stage{font-size:1.35rem;text-align:center}
body.projector .qrwrap img{width:min(62vh,560px)}
body.projector .projectorbar{display:flex;gap:1rem;justify-content:center;align-items:center;
position:fixed;left:0;right:0;bottom:0;padding:.35rem;background:rgba(5,10,36,.72);
color:#c3cdf5;font-size:.85rem;opacity:.25;transition:opacity .2s;z-index:50}
body.projector .projectorbar:hover{opacity:1}
@media (prefers-reduced-motion:reduce){
 *,*::before,*::after{animation-duration:.001s!important;animation-iteration-count:1!important;
 transition:none!important}}
"""

_FX = """<canvas id="fx" aria-hidden="true"></canvas>
<script>
// 跨年煙火/彩帶（本機 canvas 產生，離線可用；不阻擋操作）
(function(){
  document.querySelectorAll('.ny-year').forEach(el=>{
    const now=new Date(), y=now.getMonth()===11?now.getFullYear()+1:now.getFullYear();
    el.textContent='迎接 '+y+'・新年快樂';});
  const cv=document.getElementById('fx'), ctx=cv.getContext('2d');
  const reduced=matchMedia('(prefers-reduced-motion: reduce)').matches;
  let parts=[], raf=null;
  function size(){cv.width=innerWidth;cv.height=innerHeight;}
  size(); addEventListener('resize',size);
  const COLORS=['#ffd166','#fff3c4','#ff6b5e','#42a5f5','#ffffff','#ffb020'];
  function burst(x,y,count,power){
    for(let i=0;i<count;i++){
      const a=Math.random()*Math.PI*2, v=(Math.random()*.75+.25)*power;
      parts.push({x,y,vx:Math.cos(a)*v,vy:Math.sin(a)*v-2.2,g:.055+Math.random()*.04,
        life:1,decay:.008+Math.random()*.01,size:2+Math.random()*3.4,
        color:COLORS[(Math.random()*COLORS.length)|0],
        rect:Math.random()<.45,rot:Math.random()*Math.PI,vr:(Math.random()-.5)*.3});}}
  function tick(){
    ctx.clearRect(0,0,cv.width,cv.height);
    parts=parts.filter(p=>p.life>0);
    for(const p of parts){
      p.x+=p.vx;p.y+=p.vy;p.vy+=p.g;p.vx*=.985;p.life-=p.decay;p.rot+=p.vr;
      ctx.save();ctx.globalAlpha=Math.max(p.life,0);ctx.fillStyle=p.color;
      ctx.translate(p.x,p.y);ctx.rotate(p.rot);
      if(p.rect)ctx.fillRect(-p.size,-p.size/2,p.size*2,p.size);
      else{ctx.beginPath();ctx.arc(0,0,p.size*.62,0,7);ctx.fill();}
      ctx.restore();}
    raf=parts.length?requestAnimationFrame(tick):(ctx.clearRect(0,0,cv.width,cv.height),null);}
  window.celebrate=function(kind){
    if(reduced)return;
    const W=cv.width,H=cv.height,small=W<640;
    if(kind==='champion'){
      const n=small?70:110;
      burst(W*.22,H*.3,n,7.5);burst(W*.78,H*.26,n,7.5);
      setTimeout(()=>burst(W*.5,H*.2,n,8.5),260);
      setTimeout(()=>{burst(W*.34,H*.36,n*.8,7);burst(W*.66,H*.36,n*.8,7);},560);
    }else if(kind==='buzz'){
      burst(W*.5,H*.34,small?55:85,6.8);
    }else{
      burst(W*.18,H*.2,small?30:48,5.6);burst(W*.84,H*.18,small?30:48,5.6);}
    if(!raf)raf=requestAnimationFrame(tick);};
  addEventListener('load',()=>setTimeout(()=>celebrate('welcome'),350));
})();
</script>"""

LANDING_HTML = """<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>跨年同樂活動</title><style>""" + _CSS + """
body{display:grid;place-items:center;min-height:100vh;text-align:center;padding:2rem}
a{color:var(--accent);font-size:1.3rem}</style></head><body><main>
<div class="party-title"><span class="title-emoji">🎆</span> 跨年紅藍大對決</div><div class="party-sub">猜台劇 × 猜歌・新年派對遊戲秀</div><div><span class="ny-badge ny-year"></span></div>
<p class="muted">玩家請掃主持人投影幕上的 QR code 加入，<br>或點下方連結輸入房間碼。</p>
<p><a href="/join">玩家加入</a></p>
<p class="muted">主持人請用伺服器啟動時主控台印出的主持人連結（勿分享給玩家）。</p>
</main>""" + _FX + """</body></html>"""

HOST_HTML = """<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>主持人｜跨年同樂活動</title><style>""" + _CSS + """
header{display:flex;gap:1rem;align-items:center;justify-content:space-between;
padding:1rem 1.5rem;border-bottom:1px solid var(--line);flex-wrap:wrap}
main{display:grid;grid-template-columns:1fr 340px;gap:1rem;padding:1rem 1.5rem}
@media(max-width:900px){main{grid-template-columns:1fr}}
.row{display:flex;gap:.6rem;flex-wrap:wrap;align-items:center;margin:.6rem 0}
.qrwrap{display:flex;gap:2rem;align-items:center;flex-wrap:wrap}
.qrwrap img{width:min(46vh,420px);height:auto;background:#fff;border-radius:1rem;padding:8px}
.joinurl{font-size:clamp(1.2rem,3vw,2rem);font-weight:800;word-break:break-all}
.clue{font-size:clamp(2rem,6vw,4.2rem);font-weight:900;text-align:center;
padding:2rem 1rem;line-height:1.4}
.winner{font-size:clamp(1.6rem,4vw,2.6rem);font-weight:900;color:var(--accent);text-align:center}
table{width:100%;border-collapse:collapse}td,th{padding:.45rem;border-bottom:1px solid var(--line)}
.score{font-weight:900;font-size:1.3rem;text-align:right}
.hostonly{border:1px dashed var(--bad);border-radius:.6rem;padding:.6rem;margin-top:.8rem}
iframe,video,img.media{width:100%;aspect-ratio:16/9;border:0;border-radius:.8rem}
img.media{object-fit:contain;background:#000}
.audiomask{position:relative;text-align:center;padding:2.2rem 1rem;border-radius:1rem;
background:radial-gradient(ellipse at 50% 120%,#3b2a6b,#101736 70%);overflow:hidden}
.audiomask .note{font-size:4.5rem;line-height:1}
.eq{display:flex;gap:.35rem;justify-content:center;align-items:flex-end;height:3.2rem;margin:1rem 0}
.eq i{width:.55rem;border-radius:.3rem;background:linear-gradient(#ffd54d,#ff8a3d);height:20%}
.audiomask.playing .eq i{animation:eqbounce .7s ease-in-out infinite alternate}
.eq i:nth-child(2n){animation-delay:.15s}.eq i:nth-child(3n){animation-delay:.3s}
.eq i:nth-child(4n){animation-delay:.45s}
@keyframes eqbounce{from{height:15%}to{height:100%}}
@media (prefers-reduced-motion:reduce){.audiomask.playing .eq i{animation:none;height:55%}}
.progress{height:.6rem;border-radius:.3rem;background:#ffffff2b;overflow:hidden;margin:1rem auto;max-width:560px}
.progress i{display:block;height:100%;width:0;background:linear-gradient(90deg,#ffd54d,#ff8a3d)}
.avatar{display:inline-flex;align-items:center;justify-content:center;width:2.2rem;height:2.2rem;border-radius:50%;font-size:1.35rem;vertical-align:middle;position:relative;flex:none}
.avatar .acc{position:absolute;right:-.35rem;bottom:-.35rem;font-size:.8rem}
.avatar-grid{display:grid;grid-template-columns:repeat(5,1fr);gap:.5rem;margin:.4rem 0 .9rem}
.avatar-grid button{padding:.45rem .1rem;border-radius:.9rem;font-size:1.9rem;line-height:1.15;background:#ffffff14;border:2px solid transparent;color:#1c2340}
.avatar-grid button small{display:block;font-size:.78rem;font-weight:900;color:#1c2340;text-shadow:0 1px 0 rgba(255,255,255,.55)}
.avatar-grid button.sel{border-color:var(--gold);box-shadow:0 0 0 2px var(--gold),0 0 16px #f5b30166;transform:scale(1.06)}
.scorebar{height:.7rem;border-radius:.35rem;background:#ffffff26;overflow:hidden;margin:.5rem auto;max-width:320px}
.scorebar i{display:block;height:100%;width:0;border-radius:.35rem;transition:width .9s ease}
.team-red .scorebar i{background:linear-gradient(90deg,#ff8a75,#e53935)}
.team-blue .scorebar i{background:linear-gradient(90deg,#7cc4ff,#1e88e5)}
.teamcard{position:relative}
.teamcard.overtaking{animation:overtakeglow 1.2s ease-in-out 2}
@keyframes overtakeglow{0%,100%{transform:scale(1)}50%{transform:scale(1.06);box-shadow:0 0 34px var(--gold)}}
.floatpoints{position:absolute;right:.8rem;top:.4rem;font-weight:950;font-size:1.5rem;color:var(--gold);animation:floatup 1.6s ease-out forwards;pointer-events:none}
@keyframes floatup{from{opacity:0;transform:translateY(10px)}25%{opacity:1}to{opacity:0;transform:translateY(-34px)}}
.testbanner{display:none;background:repeating-linear-gradient(45deg,#5b3a00 0 18px,#7a4d00 18px 36px);color:#ffe9a8;font-weight:950;text-align:center;padding:.7rem 1rem;font-size:1.15rem;letter-spacing:.06em;border-bottom:3px solid var(--gold)}
.testbanner button{margin-left:1rem;padding:.35rem .9rem}
.testpanel{border:2px dashed var(--gold)}
.testpanel select{max-width:100%}
.overtake-banner{text-align:center;font-size:clamp(1.8rem,5vw,3rem);font-weight:950;color:var(--gold);animation:pop .5s ease-out;margin:.6rem 0}
@media (prefers-reduced-motion:reduce){.teamcard.overtaking,.floatpoints,.overtake-banner{animation:none}.scorebar i{transition:none}}

</style></head><body>
<header>
  <div><div class="party-title"><span class="title-emoji">🎆</span> 跨年紅藍大對決</div><div class="party-sub">猜台劇 × 猜歌・新年派對遊戲秀 <span class="ny-badge ny-year"></span></div></div>
  <div id="headinfo" class="muted"></div>
  <div class="row">
    <button class="good" onclick="toggleProjector()">📽️ 投影模式</button>
    <button class="secondary" onclick="act('reset')">重置回大廳</button>
    <button class="secondary" onclick="act('finish')">結束遊戲</button>
  </div>
</header>
<div class="testbanner" id="testbanner">🧪 測試模式（主持人單人測試，虛擬玩家搶答）— 活動當天請勿使用
<button class="secondary" onclick="act('exit_test_mode')">退出測試模式</button></div>
<main>
  <section>
    <div class="card" id="lobby"></div>
    <div class="card" id="mediacard" style="margin-top:1rem;display:none">
      <div id="mediahead" class="muted" style="margin-bottom:.6rem"></div>
      <div id="mediabox"></div>
    </div>
    <div class="card" id="stage" style="margin-top:1rem"></div>
    <div class="card testpanel" id="testpanel" style="margin-top:1rem;display:none"></div>
  </section>
  <aside id="answerspanel"><div class="card"><h2>👀 每個人的回答</h2>
    <div id="answerslist"></div></div></aside>
  <aside id="boardaside">
    <div class="card"><h2>🏆 排行榜</h2><div id="board"></div></div>
    <div class="card" style="margin-top:1rem"><h2>👥 已加入 <span id="pcount"></span></h2>
    <div id="players"></div></div>
  </aside>
</main>
<div class="projectorbar"><span>📽️ 投影模式｜空白 播放/暫停・O 開放作答・1 結束作答結算・H 提示・R 揭曉・N 下一題・P 退出</span>
<button class="secondary" onclick="toggleProjector()">退出投影</button></div>
<script>
const token = new URLSearchParams(location.search).get('token') || '';
let S = null, showAnswer = false, lastJoinUrl = '', lastTeamSig = '', lastFxKey = '';
const esc = s => String(s ?? '').replace(/[&<>"']/g,
  c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function avatarHtml(emoji, bg) {
  return '<span class="avatar" style="background:' + esc(bg || '#888') + '">' +
    esc(emoji || '🐾') + '</span>';
}
let staleShown = false;
function showStaleLink() {
  if (staleShown) return; staleShown = true;
  const div = document.createElement('div');
  div.style.cssText = 'position:fixed;inset:auto 1rem 1rem 1rem;z-index:99;' +
    'background:#fff3cd;color:#5b4300;border:2px solid #ffb020;border-radius:1rem;' +
    'padding:1rem 1.2rem;font-weight:800;box-shadow:0 12px 40px rgba(0,0,0,.5)';
  div.textContent = '⚠️ 這個主持人連結已失效（伺服器重啟或換了 token）。' +
    '請改開終端機印出的最新主持人連結；新版伺服器重啟會沿用同一連結。';
  document.body.appendChild(div);
}
async function act(action, extra = {}) {
  const r = await fetch('/api/host/action', {method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({token, action, ...extra})});
  const d = await r.json();
  if (!d.ok) { if (r.status === 401) showStaleLink(); else alert(d.error || '操作失敗'); }
  return d;
}
fetch('/api/state?role=host&token=' + encodeURIComponent(token))
  .then(r => { if (r.status === 401) showStaleLink(); }).catch(() => {});
// ---- 媒體播放（只播本機下載處理後檔案；YouTube 嵌入常被停用且標題露答案）----
let mediaKey = '', mediaTimer = null;
let playState = {playing:false, offset:0, startedAt:0, dur:0};
const MUSIC_TYPES = ['music_intro','music_lyrics','music_bridge','music_ending','drama_theme_song'];
function segDur(q) {
  const m = q.media || {};
  return (m.start != null && m.end != null) ? (m.end - m.start) : null;
}
function setPlayingUI(on) {
  const mask = document.getElementById('audiomask');
  if (mask) mask.classList.toggle('playing', on);
  const btn = document.getElementById('playbtn');
  if (btn) btn.textContent = on ? '⏸️ 暫停' : '▶️ 播放片段';
}
function stopProgress() { if (mediaTimer) { clearInterval(mediaTimer); mediaTimer = null; } }
function tickProgress() {
  const bar = document.getElementById('progressbar');
  const label = document.getElementById('playtime');
  if (!bar || !playState.dur) return;
  let pos = playState.offset +
    (playState.playing ? (Date.now() - playState.startedAt) / 1000 : 0);
  pos = Math.min(pos, playState.dur);
  bar.style.width = (pos / playState.dur * 100) + '%';
  if (label) label.textContent = pos.toFixed(1) + ' / ' + playState.dur.toFixed(1) + ' 秒';
  if (pos >= playState.dur && playState.playing) mediaPause(true);
}
function mediaPlay() {
  const audio = document.getElementById('localaudio');
  if (!audio) return;
  const dur = segDur(S.host_question);
  playState.dur = dur;
  if (audio.ended || (dur && audio.currentTime >= dur - .05)) audio.currentTime = 0;
  audio.play();
  playState.playing = true; playState.startedAt = Date.now();
  setPlayingUI(true); stopProgress(); mediaTimer = setInterval(tickProgress, 100);
}
function mediaPause(ended) {
  const audio = document.getElementById('localaudio');
  if (audio) audio.pause();
  if (playState.playing)
    playState.offset += (Date.now() - playState.startedAt) / 1000;
  if (playState.dur) playState.offset = Math.min(playState.offset, playState.dur);
  playState.playing = false; setPlayingUI(false); tickProgress(); stopProgress();
  if (ended) { const l = document.getElementById('playtime');
    if (l) l.textContent += '（片段結束）'; }
}
function mediaReplay() {
  const audio = document.getElementById('localaudio');
  if (!audio) return;
  playState.offset = 0; audio.currentTime = 0; mediaPlay();
}
function mediaToggle() { playState.playing ? mediaPause(false) : mediaPlay(); }
function audioMaskHtml(q, inner) {
  const dur = segDur(q);
  return '<div class="audiomask" id="audiomask"><div class="note">🎵</div>' +
    '<div class="eq"><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i></div>' +
    '<p class="muted">猜歌題只播放聲音，不顯示畫面與歌名</p>' +
    (q.clue_text ? '<p style="font-size:1.3rem">' + esc(q.clue_text) + '</p>' : '') +
    '<div class="progress"><i id="progressbar"></i></div>' +
    '<p class="muted" id="playtime">0.0' +
    (dur ? ' / ' + dur.toFixed(1) : '') + ' 秒</p>' +
    '<div class="row" style="justify-content:center">' +
    '<button class="good" id="playbtn" onclick="mediaToggle()">▶️ 播放片段</button>' +
    '<button class="secondary" onclick="mediaReplay()">🔁 重播</button></div>' +
    inner + '</div>';
}
function notDownloadedHtml(q) {
  // 主持人專用提示：不嵌入 YouTube（會被停用／露劇名），請先跑下載腳本
  return '<div class="clue">' + esc(q.clue_text || q.prompt) + '</div>' +
    '<p style="text-align:center;font-size:1.15rem">⚠️ 本題媒體尚未下載（題目 ' +
    esc(q.id) + '）<br>請先在專案資料夾執行：<br>' +
    '<code>python3 scripts/download_media.py --only ' + esc(q.id) + '</code><br>' +
    '<span class="muted">下載處理完成後重新整理主持人頁即可播放；' +
    '或先跳過本題。</span></p>';
}
function renderMedia(q) {
  const card = document.getElementById('mediacard');
  const box = document.getElementById('mediabox');
  const head = document.getElementById('mediahead');
  if (!q) { card.style.display = 'none'; mediaKey = ''; return; }
  const m = q.media || {};
  const revealed = S.phase === 'revealed';
  const key = q.id + '|' + (m.local_name || '') + '@' + (m.local_version || '') + '|' +
    (m.local_reveal_name || '') + '|' + (revealed ? 'revealed' : 'live');
  card.style.display = '';
  if (S.countdown_seconds > 0 && S.phase === 'playing') {
    head.textContent = q.type_label + '・第 ' + (S.question_index + 1) +
      ' / ' + S.question_total + ' 題';
    if (mediaKey !== 'countdown|' + q.id) {
      mediaKey = 'countdown|' + q.id; stopProgress();
      const endAt = Date.now() + S.countdown_seconds * 1000;
      box.innerHTML = '<div id="countdownnum" style="text-align:center;' +
        'font-size:clamp(6rem,22vw,13rem);font-weight:950;color:var(--gold);' +
        'line-height:1.15;text-shadow:0 6px 34px rgba(255,158,44,.55)">3</div>' +
        '<p style="text-align:center;font-size:1.3rem">準備作答…</p>';
      const tick = () => {
        const el = document.getElementById('countdownnum');
        if (!el) return;
        const left = Math.ceil((endAt - Date.now()) / 1000);
        el.textContent = left > 0 ? left : '開始！';
        if (left > 0) setTimeout(tick, 120);
      };
      tick();
    }
    return;
  }
  head.textContent = q.type_label + '・第 ' + (S.question_index + 1) + ' / ' +
    S.question_total + ' 題' + (m.local_name ? '・本機遮蔽版' : '・尚未下載');
  if (key === mediaKey) return;  // 同一題不重建播放器，SSE 重繪不中斷播放
  mediaKey = key; stopProgress();
  playState = {playing:false, offset:0, startedAt:0, dur:segDur(q)};
  const isMusic = MUSIC_TYPES.includes(q.type);
  const toUrl = (name, ver) => name
    ? '/media-cache/' + name.split('/').map(encodeURIComponent).join('/') +
      '?token=' + encodeURIComponent(token) + '&v=' + (ver || '') : null;
  const localUrl = toUrl(m.local_name, m.local_version);
  const revealUrl = toUrl(m.local_reveal_name, m.local_reveal_version);
  const sourceLink = revealed && m.url
    ? '<p class="muted" style="text-align:center">來源：<a href="' + esc(m.url) +
      '" target="_blank" rel="noopener">' + esc(m.source || m.url) + '</a></p>' : '';
  if (isMusic) {
    if (!localUrl) { box.innerHTML = notDownloadedHtml(q); return; }
    box.innerHTML = audioMaskHtml(q,
      '<audio id="localaudio" preload="auto" autoplay src="' + esc(localUrl) + '"></audio>') +
      sourceLink;
    const audio = document.getElementById('localaudio');
    audio.addEventListener('timeupdate', () => {
      playState.offset = audio.currentTime;
      const dur = segDur(q);
      if (dur && audio.currentTime >= dur) mediaPause(true);
      else tickProgress();
    });
    audio.addEventListener('ended', () => mediaPause(true));
    return;
  }
  // 台劇題：揭曉後優先未遮蔽版，否則遮蔽版；未下載顯示提示
  const showUrl = revealed && revealUrl ? revealUrl : localUrl;
  if (!showUrl) { box.innerHTML = notDownloadedHtml(q); return; }
  const clue = q.clue_text
    ? '<p style="text-align:center;font-size:1.4rem">' + esc(q.clue_text) + '</p>' : '';
  if (/\\.(jpe?g|png|webp)$/i.test(showUrl.split('?')[0])) {
    box.innerHTML = '<img class="media" src="' + esc(showUrl) +
      '" alt="題目畫面">' + clue + sourceLink;
  } else {
    box.innerHTML = '<video controls preload="auto" autoplay src="' + esc(showUrl) +
      '"></video>' + clue + sourceLink;
  }
}
function renderLobby() {
  const el = document.getElementById('lobby');
  if (S.phase !== 'lobby') {
    el.innerHTML = '<div class="row"><span class="muted">加入網址（中途加入）</span>' +
      '<b>' + esc(S.join_url) + '</b><span class="muted">房間碼</span><b>' +
      esc(S.room_code) + '</b></div>';
    lastTeamSig = '';
    return;
  }
  const teamSig = S.teams.map(t => t.id + ':' + t.name).join('|') + S.mode;
  el.innerHTML =
    '<h2>📱 掃 QR code 加入（房間碼 ' + esc(S.room_code) + '）</h2>' +
    '<div class="qrwrap"><img id="qrimg" alt="玩家加入 QR code">' +
    '<div><p class="muted">掃不到時手動輸入網址：</p>' +
    '<div class="joinurl">' + esc(S.join_url) + '</div>' +
    '<p>已加入 <b>' + S.player_count + '</b> 人</p>' +
    '<div class="row"><label>QR 使用的區網 IP</label>' +
    '<select id="ipsel">' + S.ip_candidates.map(ip =>
      '<option ' + (ip === S.join_ip ? 'selected' : '') + '>' + esc(ip) + '</option>').join('') +
    '</select><input id="ipmanual" placeholder="或手動輸入 IP" size="15">' +
    '<button class="secondary" onclick="setIp()">切換 IP 重新產生 QR</button></div>' +
    '<p class="muted">手機與主持人筆電要連同一個 Wi-Fi；掃描後只需填暱稱、選隊伍。</p>' +
    '</div></div>' +
    '<h2>⚙️ 開場設定</h2><div class="row"><label>題庫</label><select id="banksel">' +
    S.banks.map(b => '<option value="' + b.bank_id + '"' +
      (b.bank_id === S.bank_id ? ' selected' : '') + '>' + esc(b.title) +
      '（核心 ' + (b.core_question_count || b.question_count) + ' 題＋備用 ' +
      (b.reserve_question_count || 0) + ' 題）</option>').join('') + '</select>' +
    '<label>模式</label><select id="modesel">' +
    '<option value="team"' + (S.mode === 'team' ? ' selected' : '') + '>紅藍兩隊</option>' +
    '<option value="solo"' + (S.mode === 'solo' ? ' selected' : '') + '>個人</option></select>' +
    '<label>答錯扣分</label><select id="pensel">' +
    [['none','不扣分'],['half','扣一半'],['full','扣全分']].map(([v,t]) =>
      '<option value="' + v + '"' + (S.wrong_penalty === v ? ' selected' : '') + '>' + t + '</option>').join('') +
    '</select><label>手機作答</label><select id="anssel">' +
    [['mixed','混合（畫面題四選一・聲音題輸入）'],['choice','全部四選一'],['input','全部輸入']]
      .map(([v,t]) => '<option value="' + v + '"' +
        (S.answer_mode === v ? ' selected' : '') + '>' + t + '</option>').join('') +
    '</select></div>' +
    '<div class="row">' + (S.reserve_enabled
      ? '<span>✅ 已啟用備用加賽題（核心 ' + S.core_question_total + ' 題後接續 ' +
        S.reserve_question_total + ' 題）</span>'
      : '<button class="secondary" onclick="act(\\'enable_reserve\\')">＋ 啟用備用加賽題（+' +
        S.reserve_question_total + ' 題，節奏快／同分時用）</button>' +
        '<span class="muted">預設只玩核心 ' + S.core_question_total + ' 題，約 2 小時</span>') +
    '</div>' +
    '<div id="teamedit"></div>' +
    '<div class="row"><button class="good" style="font-size:1.3rem" ' +
    'onclick="act(\\'start_game\\')">▶️ 開始遊戲</button>' +
    '<button class="secondary" style="font-size:1.15rem" ' +
    'onclick="act(\\'start_test_mode\\')">🧪 測試模式（單人，不需玩家加入）</button></div>' +
    '<p class="muted">測試模式會自動建立紅藍虛擬玩家，主持人一鍵模擬作答、跳題檢查媒體；退出後清除測試分數，不影響正式局。</p>';
  if (S.join_url !== lastJoinUrl) {
    lastJoinUrl = S.join_url;
    document.getElementById('qrimg').src =
      '/api/qr.svg?token=' + encodeURIComponent(token) + '&u=' + encodeURIComponent(S.join_url);
  } else {
    const img = document.getElementById('qrimg');
    img.src = '/api/qr.svg?token=' + encodeURIComponent(token) +
      '&u=' + encodeURIComponent(S.join_url);
  }
  document.getElementById('banksel').onchange = e => act('select_bank', {bank_id: e.target.value});
  document.getElementById('modesel').onchange = e => act('set_mode', {mode: e.target.value});
  document.getElementById('pensel').onchange = e => act('set_penalty', {wrong_penalty: e.target.value});
  document.getElementById('anssel').onchange = e => act('set_answer_mode', {answer_mode: e.target.value});
  if (teamSig !== lastTeamSig || !document.getElementById('teamedit').innerHTML) {
    lastTeamSig = teamSig;
    document.getElementById('teamedit').innerHTML = S.mode !== 'team' ? '' :
      '<div class="row"><b>紅藍兩隊</b><span class="muted">（固定兩隊，可改隊名，配色不變）</span>' +
      S.teams.map(t =>
        '<span class="team-' + esc(t.color || '') + '"><span class="dot"></span>' +
        '<span class="chip">' + esc(t.color_label || '') + '</span> ' +
        '<input value="' + esc(t.name) + '" size="8" aria-label="' + esc(t.color_label || '') + '隊名" ' +
        'onchange="act(\\'rename_team\\',{team_id:\\'' + t.id + '\\',name:this.value})"></span>'
      ).join('') + '</div>';
  }
}
function setIp() {
  const manual = document.getElementById('ipmanual').value.trim();
  act('set_join_ip', {ip: manual || document.getElementById('ipsel').value});
}

// ---- 計分動畫：數字滾動、飄字、反超提示（伺服器分數為準）----
const prevScores = {}; let lastOvertakeSeq = 0;
const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)').matches;
function animateScores(root) {
  (root || document).querySelectorAll('[data-anim-score]').forEach(el => {
    const key = el.dataset.animScore, to = +el.dataset.score;
    const from = prevScores[key];
    const bar = el.closest('.teamcard') &&
      el.closest('.teamcard').querySelector('.scorebar i');
    if (bar) bar.style.width = el.dataset.bar + '%';
    if (from === undefined || from === to || reducedMotion) {
      el.textContent = to;
    } else {
      const t0 = performance.now(), dur = 900;
      const step = now => {
        const k = Math.min(1, (now - t0) / dur);
        el.textContent = Math.round(from + (to - from) * (1 - Math.pow(1 - k, 3)));
        if (k < 1) requestAnimationFrame(step);
      };
      requestAnimationFrame(step);
      const card = el.closest('.teamcard');
      if (card && to !== from) {
        const f = document.createElement('span');
        f.className = 'floatpoints';
        f.textContent = (to > from ? '+' : '') + (to - from);
        card.appendChild(f); setTimeout(() => f.remove(), 1700);
      }
    }
    prevScores[key] = to;
  });
}
function overtakeBanner(S) {
  const o = S.last_overtake;
  if (!o || o.seq === lastOvertakeSeq) return '';
  lastOvertakeSeq = o.seq;
  let text = '';
  if (o.team && o.team.type === 'overtake')
    text = '🔥 反超！' + esc(o.team_name || '') + ' 領先！';
  else if (o.team && o.team.type === 'tie')
    text = '🤝 追平了！兩隊同分！';
  else if (o.team && o.team.type === 'lead')
    text = '🚀 ' + esc(o.team_name || '') + ' 取得領先！';
  else if (o.player && o.player.type === 'overtake')
    text = '👤 個人排名反超：' + esc(o.player_name || '') + '！';
  if (text && typeof celebrate === 'function') celebrate('buzz');
  return text ? '<div class="overtake-banner">' + text + '</div>' : '';
}
function awardsHtml(S, final) {
  const a = (S.settlement && S.settlement.awards) || S.awards;
  if (!a) return '';
  const names = list => list.map(m => avatarHtml(m.avatar_emoji, m.avatar_bg) + ' ' + esc(m.nickname) +
    '（' + esc(m.team_name || '') + '）').join('、') || '—';
  const fastest = a.fastest.length
    ? names(a.fastest) + '・最快 ' +
      (a.fastest[0].best_reaction_ms / 1000).toFixed(2) + ' 秒' +
      (a.fastest[0].best_question_answer
        ? '（題目：' + esc(a.fastest[0].best_question_answer) + '）' : '')
    : '尚無答對紀錄';
  return '<h3>' + ('🏅 正式頒獎') + '</h3>' +
    '<table>' +
    '<tr><td>🏆 MVP</td><td>' + names(a.mvp) + '</td>' +
    '<td style="text-align:right;font-weight:900">' +
    (a.mvp.length ? a.mvp[0].score + ' 分' : '') + '</td></tr>' +
    '<tr><td>⚡ 搶答王</td><td colspan="2">' + fastest + '</td></tr>' +
    '<tr><td>🥬 菜逼八</td><td>' + names(a.lowest) +
    '，頒發新鮮菜一顆，補充元氣明年再戰！</td>' +
    '<td style="text-align:right;font-weight:900">' +
    (a.lowest.length ? a.lowest[0].score + ' 分' : '') + '</td></tr>' +
    '</table>';
}
function settlementHtml(S) {
  const st = S.settlement; if (!st) return '';
  const memberRows = t => t.members.length ? t.members.map((m, i) =>
    '<tr><td>' + (i + 1) + '. ' + avatarHtml(m.avatar_emoji, m.avatar_bg) + ' ' + esc(m.nickname) + '</td>' +
    '<td style="text-align:right">本回合 ' + (m.round_score >= 0 ? '+' : '') +
    m.round_score + '</td><td style="text-align:right;font-weight:900">' +
    '<span data-anim-score="member:' + m.player_id + '" data-score="' + m.score +
    '">' + m.score + '</span> 分</td><td class="muted">答對 ' + m.correct_count +
    '・答錯 ' + m.wrong_count + '</td></tr>').join('')
    : '<tr><td class="muted">尚無成員</td></tr>';
  const teamCard = t => '<div class="teamcard team-' + esc(t.color || '') + '">' +
    '<div class="tname"><span class="dot"></span>' + esc(t.name) + '（' +
    esc(t.color_label || '') + '）</div>' +
    '<div class="tscore" data-anim-score="team:' + t.entity_id +
    '" data-score="' + t.score + '" data-bar="' +
    (Math.max(...st.teams.map(x => x.score), 1) > 0
      ? Math.round(t.score / Math.max(...st.teams.map(x => x.score), 1) * 100)
      : 0) + '">' + t.score + '</div><div class="scorebar"><i></i></div>' +
    '<p class="muted">本回合 ' + (t.round_score >= 0 ? '+' : '') + t.round_score +
    ' 分</p><table>' + memberRows(t) + '</table></div>';
  const ranking = st.players.map((m, i) =>
    '<tr><td>' + (i + 1) + '</td><td>' + avatarHtml(m.avatar_emoji, m.avatar_bg) + ' ' + esc(m.nickname) + '（' +
    esc(m.team_name || '') + '）</td>' +
    '<td style="text-align:right;font-weight:900">' +
    '<span data-anim-score="rank:' + m.player_id + '" data-score="' + m.score +
    '">' + m.score + '</span> 分</td></tr>').join('');
  return '<h2 style="text-align:center">📊 ' +
    (S.phase === 'finished' ? '最終結算' : '回合 ' + st.round + ' 結算') +
    '</h2><div class="versus">' +
    st.teams.map(teamCard).join('<div class="vs">VS</div>') + '</div>' +
    '<h3>👤 個人排名</h3><table>' + ranking + '</table>' +
    (S.phase === 'finished' ? awardsHtml(S, true) : '');
}
function renderStage() {
  const el = document.getElementById('stage');
  if (S.phase === 'lobby') {
    renderMedia(null);
    el.innerHTML = '<p class="big" style="text-align:center">' + esc(S.message) + '</p>' +
      '<p class="muted" style="text-align:center">選好題庫與隊伍後按「開始遊戲」。</p>';
    return;
  }
  if (S.phase === 'round_end') {
    renderMedia(null);
    el.innerHTML = settlementHtml(S) +
      '<div class="row" style="justify-content:center">' +
      (S.reserve_available
        ? '<button class="secondary" onclick="act(\\'enable_reserve\\')">＋ 啟用備用加賽題</button>' : '') +
      '<button class="good" style="font-size:1.3rem" ' +
      'onclick="act(\\'continue_round\\')">' +
      (S.question_index + 1 >= S.question_total
        ? '🏁 最後展示結算畫面' : '繼續下一回合 ▶️') + '</button></div>';
    return;
  }
  if (S.phase === 'finished') {
    renderMedia(null);
    const champ = S.leaderboard[0];
    el.innerHTML = '<div class="clue champion team-' + esc(champ && champ.color ? champ.color : '') +
      '">🏆 冠軍：<span class="dot"></span>' + esc(champ ? champ.name : '—') +
      (champ ? '（' + champ.score + ' 分）' : '') + '</div>' +
      '<div class="row" style="justify-content:center">' +
      (S.reserve_available
        ? '<button class="good" style="font-size:1.2rem" onclick="act(\\'enable_reserve\\')">▶️ 接續備用加賽題（+' +
          S.reserve_question_total + ' 題）</button>' : '') +
      '<button onclick="act(\\'reset\\')">再來一場（回大廳）</button></div>' +
      settlementHtml(S);
    return;
  }
  const q = S.host_question;
  if (!q) { renderMedia(null); el.innerHTML = ''; return; }
  renderMedia(q);
  let h = '<div class="row" style="justify-content:space-between">' +
    '<span>' + (q.reserve ? '備用加賽' : '回合 ' + q.round) +
    '・第 ' + (S.question_index + 1) + ' / ' + S.question_total + ' 題</span>' +
    '<span>' + esc(q.type_label) + '・' + esc(q.difficulty) + '・本題 ' + q.award_value + ' 分' +
    (q.round === 4 ? '（回合 4 雙倍）' : '') + (S.hint_shown ? '（提示減半）' : '') + '</span></div>' +
    '<p class="muted">' + esc(q.prompt) + '（答：' + esc(q.answer_parts.join('＋')) + '）</p>' +
    '';
  if (S.phase === 'revealed') {
    h += '<div class="clue">✅ ' + esc(S.revealed_answer) + '</div>' +
      '<p style="text-align:center">' + esc(S.message) + '</p>' +

      '<div class="row" style="justify-content:center">' +
      '<button class="good" style="font-size:1.2rem" onclick="showAnswer=false;act(\\'next_question\\')">下一題 ▶️</button>' +
      (S.reserve_available
        ? '<button class="secondary" onclick="act(\\'enable_reserve\\')">＋ 啟用備用加賽題</button>' : '') +
      '</div>';
  } else {
    if (S.answering_open) {
      h += '<div class="winner">📱 全員作答中（' +
        (S.answer_format === 'choice' ? '四選一' : '輸入題') + '）<br>' +
        '<span style="font-size:1.4rem">已作答 ' + S.submitted_count +
        ' / ' + S.player_count + ' 人</span></div>' +
        '<div class="row" style="justify-content:center">' +
        (S.submitted_count >= S.player_count && S.player_count > 0
          ? '<button class="good" style="font-size:1.2rem" onclick="act(\'show_submissions\')">👀 秀出全員回答</button>' : '') +
        '<button class="good" style="font-size:1.2rem" onclick="act(\'close_answering\')">⏹️ 結束作答並結算</button></div>';
    } else if (S.submissions_visible && S.submissions && S.submissions.length) {
      h += '<div class="winner">👀 全員回答（右邊）</div>' +
        '<div class="row" style="justify-content:center">' +
        '<button class="good" style="font-size:1.2rem" onclick="act(\'close_answering\')">⏹️ 結算計分</button></div>';
    } else {
      h += '<p style="text-align:center" class="muted">' + esc(S.message) + '</p>' +
        '<div class="row" style="justify-content:center">' +
        ((S.countdown_seconds > 0)
          ? '<span class="muted">倒數後自動開放作答</span>'
          : '<button class="good" style="font-size:1.2rem" onclick="act(\'open_answering\')">📱 開放全員作答</button>') + '</div>';
    }
    h += '<div class="row" style="justify-content:center">' +
      (S.hint_shown ? '<span>💡 提示：' + esc(q.hint) + '</span>'
        : '<button class="secondary" onclick="act(\\'show_hint\\')">💡 顯示提示（得分減半）</button>') +
      '<button class="secondary" onclick="act(\\'reveal\\')">公布答案（本題結束）</button>' +
      '<button class="secondary" onclick="showAnswer=false;act(\\'next_question\\')">跳過本題</button>' +
      (S.reserve_available
        ? '<button class="secondary" onclick="act(\\'enable_reserve\\')">＋ 啟用備用加賽題</button>' : '') +
      '</div>';
    if (S.locked_entities.length)
      h += '<p class="muted" style="text-align:center">本題已鎖定：' +
        S.locked_entities.map(id => esc((S.leaderboard.find(r => r.entity_id === id) || {}).name || id)).join('、') + '</p>';
  }
  h += '<div class="hostonly"><b>主持人專用（勿投影給玩家看）：</b>' +
    (showAnswer ? '答案 ' + esc(q.answer) + '｜可接受：' + esc(q.acceptable_answers.join('、')) +
      '｜提示：' + esc(q.hint) + '｜年份 ' + q.year
      : '<button class="secondary" onclick="showAnswer=true;render()">點我顯示答案</button>') +
    '</div>';
  el.innerHTML = h;
}
// ---- 🧪 主持人單人測試模式面板 ----
let testPanelSig = '', testReactionMs = '';
function testBuzz(teamId) {
  const extra = {team_id: teamId};
  const v = parseInt(testReactionMs, 10);
  if (!isNaN(v)) extra.reaction_ms = v;
  act('test_buzz', extra);
}
function testJump() {
  const sel = document.getElementById('testjump');
  if (sel) act('test_jump', {index: +sel.value});
}
function renderTestPanel() {
  const el = document.getElementById('testpanel');
  if (!S.test_mode) { el.style.display = 'none'; testPanelSig = ''; return; }
  el.style.display = '';
  const sig = [S.phase, S.question_index, S.buzz_state,
    S.winner ? S.winner.player_id : '', S.reserve_enabled,
    S.test_questions.map(q => q.media_downloaded ? 1 : 0).join('')].join('|');
  if (sig === testPanelSig) return;
  testPanelSig = sig;
  const canBuzz = S.phase === 'playing' && !S.winner;
  const cur = S.test_questions[S.question_index];
  const mediaNote = S.phase === 'playing' || S.phase === 'revealed'
    ? (cur && cur.media_downloaded
        ? '<p>🎬 本題媒體：✅ 已下載</p>'
        : '<p>🎬 本題媒體：⚠️ 未下載，請執行 <code>' +
          esc(cur ? cur.download_command : '') + '</code></p>')
    : '';
  el.innerHTML =
    '<h2>🧪 測試模式控制台</h2>' + mediaNote +
    '<div class="row"><b>模擬作答</b>' +
    '<button class="bad" ' + (canBuzz ? '' : 'disabled') +
    ' onclick="testBuzz(\\'team-1\\')">🔴 紅隊搶答</button>' +
    '<button ' + (canBuzz ? '' : 'disabled') +
    ' style="background:linear-gradient(180deg,#42a5f5,#1e88e5);color:#fff" ' +
    'onclick="testBuzz(\\'team-2\\')">🔵 藍隊搶答</button>' +
    '<label class="muted">模擬反應 ms（空白隨機）</label>' +
    '<input id="testreaction" type="number" min="0" max="60000" size="7" ' +
    'value="' + esc(testReactionMs) + '" ' +
    'oninput="testReactionMs=this.value">' +
    '<span class="muted">同隊多次搶答會輪流派成員；判答用上方既有按鈕（全分／半分／答錯鎖定）</span></div>' +
    '<div class="row"><b>快速跳轉</b>' +
    '<select id="testjump">' + S.test_questions.map(q =>
      '<option value="' + q.index + '"' +
      (q.index === S.question_index ? ' selected' : '') + '>第 ' +
      (q.index + 1) + ' 題｜' + (q.reserve ? '備用' : '回合 ' + q.round) +
      '｜' + esc(q.type_label) + '｜' + esc(q.id) + '｜' +
      (q.media_downloaded ? '✅已下載' : '⚠️未下載') + '</option>').join('') +
    '</select><button class="secondary" onclick="testJump()">跳到此題</button>' +
    [1,2,3,4,5].map(r =>
      '<button class="secondary" onclick="act(\\'test_jump\\',{round:' + r +
      '})">回合 ' + r + '</button>').join('') + '</div>' +
    '<div class="row">' +
    '<button class="secondary" onclick="act(\\'test_jump_settlement\\')">📊 跳回合結算</button>' +
    '<button class="secondary" onclick="act(\\'test_jump_awards\\')">🏅 跳最終頒獎</button>' +
    (S.reserve_available
      ? '<button class="secondary" onclick="act(\\'enable_reserve\\')">＋ 啟用備用題</button>' : '') +
    '<button class="secondary" onclick="act(\\'start_test_mode\\')">↺ 重新開始測試</button>' +
    '<button class="bad" onclick="act(\\'exit_test_mode\\')">退出測試模式（清除分數）</button>' +
    '</div>';
}

function renderAnswersPanel() {
  const show = !!(S && (S.submissions_visible || S.scored) &&
    S.submissions && S.submissions.length);
  document.body.classList.toggle('show-answers', show);
  if (!show) return;
  document.getElementById('answerslist').innerHTML =
    S.submissions.map(x => '<div class="ansrow">' +
      (S.scored ? (x.auto_match === 'full' ? '✅' :
        x.auto_match === 'partial' ? '◐' : '❌') : '💬') +
      ' ' + esc(x.nickname) + '（' + esc(x.entity_name) + '）：<b>' +
      esc(x.answer) + '</b>' +
      (x.reaction_ms != null ? ' <span class="muted">' +
        (x.reaction_ms / 1000).toFixed(1) + ' 秒</span>' : '') +
      '</div>').join('');
}
function render() {
  if (!S) return;
  renderAnswersPanel();
  document.getElementById('headinfo').textContent =
    (S.test_mode ? '🧪 測試模式｜' : '') +
    (S.bank_title || '') + '｜房間碼 ' + S.room_code + '｜' +
    (S.mode === 'team' ? '紅藍兩隊' : '個人模式');
  document.getElementById('testbanner').style.display =
    S.test_mode ? 'block' : 'none';
  renderLobby();
  renderStage();
  renderTestPanel();
  const fxKey = S.phase + '|' + (S.winner ? S.winner.player_id + '@' + S.question_index : '');
  if (fxKey !== lastFxKey) {
    if (S.phase === 'finished' && lastFxKey) celebrate('champion');
    else if (S.winner && lastFxKey) celebrate('buzz');
    lastFxKey = fxKey;
  }
  document.getElementById('board').innerHTML =
    overtakeBanner(S) + versusHtml(S, true);
  animateScores(document);
  document.getElementById('pcount').textContent = '（' + S.player_count + ' 人）';
  document.getElementById('players').innerHTML = S.players.map(p =>
    '<div class="row" style="justify-content:space-between"><span>' +
    avatarHtml(p.avatar_emoji, p.avatar_bg) + ' ' + esc(p.nickname) +
    (p.virtual ? ' <span class="muted">（虛擬）</span>' : '') +
    (S.mode === 'team' ? ' <span class="team-' + esc((S.teams.find(t => t.id === p.team_id) || {}).color || '') +
      '"><span class="dot"></span>' + esc((S.teams.find(t => t.id === p.team_id) || {}).name || '') + '</span>' : '') +
    '</span><span class="muted">' +
    ((S.player_leaderboard.find(r => r.player_id === p.id) || {}).score || 0) +
    ' 分</span><span><button class="secondary" onclick="act(\\'adjust_score\\',' +
    '{entity_id:\\'' + (S.mode === 'team' ? p.team_id : p.id) +
    '\\',player_id:\\'' + p.id + '\\',delta:100})">個人+100</button>' +
    '<button class="secondary" onclick="act(\\'adjust_score\\',' +
    '{entity_id:\\'' + (S.mode === 'team' ? p.team_id : p.id) +
    '\\',player_id:\\'' + p.id + '\\',delta:-100})">-100</button>' +
    '<button class="secondary" onclick="act(\\'kick_player\\',{player_id:\\'' + p.id + '\\'})">移除</button></span></div>'
  ).join('') || '<p class="muted">尚無玩家加入</p>';
}
function versusHtml(S, withAdjust) {
  if (S.mode !== 'team' || S.leaderboard.length !== 2) {
    return '<table>' + S.leaderboard.map(r =>
      '<tr><td>' + esc(r.name) + '</td><td class="score">' + r.score + '</td></tr>').join('') + '</table>';
  }
  const rows = S.teams.map(t => S.leaderboard.find(r => r.entity_id === t.id));
  const top = Math.max(rows[0].score, rows[1].score);
  const card = r => '<div class="teamcard team-' + esc(r.color || '') +
    (r.score === top && rows[0].score !== rows[1].score ? ' leading' : '') + '">' +
    '<div class="tname"><span class="dot"></span>' + esc(r.name) +
    '（' + esc(r.color_label || '') + '）</div>' +
    '<div class="tscore" data-anim-score="team:' + r.entity_id +
    '" data-score="' + r.score + '" data-bar="' +
    (top > 0 ? Math.round(r.score / top * 100) : 0) + '">' + r.score +
    '</div><div class="scorebar"><i></i></div>' +
    (r.score === top && rows[0].score !== rows[1].score ? '<span class="leadbadge">領先</span>' : '') +
    (withAdjust ? '<div class="row" style="justify-content:center">' +
      '<button class="secondary" onclick="act(\\'adjust_score\\',{entity_id:\\'' + r.entity_id + '\\',delta:100})">+100</button>' +
      '<button class="secondary" onclick="act(\\'adjust_score\\',{entity_id:\\'' + r.entity_id + '\\',delta:-100})">-100</button></div>' : '') +
    '</div>';
  return '<div class="versus">' + card(rows[0]) + '<div class="vs">VS</div>' + card(rows[1]) + '</div>' +
    (rows[0].score === rows[1].score ? '<p class="muted" style="text-align:center">目前平手</p>' : '');
}
function toggleProjector() {
  const on = document.body.classList.toggle('projector');
  if (on && document.documentElement.requestFullscreen)
    document.documentElement.requestFullscreen().catch(() => {});
  if (!on && document.fullscreenElement) document.exitFullscreen().catch(() => {});
}
document.addEventListener('keydown', e => {
  if (/INPUT|SELECT|TEXTAREA/.test(document.activeElement.tagName)) return;
  const k = e.key.toLowerCase();
  if (k === 'p') { toggleProjector(); return; }
  if (!document.body.classList.contains('projector')) return;
  if (e.code === 'Space') { e.preventDefault(); mediaToggle(); }
  else if (k === 'o') act('open_answering');
  else if (k === '1') act('close_answering');
  
  
  else if (k === 'h') act('show_hint');
  else if (k === 'r') act('reveal');
  else if (k === 'n') act('next_question');
});
if (new URLSearchParams(location.search).get('project') === '1')
  document.body.classList.add('projector');
const es = new EventSource('/api/events?role=host&token=' + encodeURIComponent(token));
let autoTestStarted = false;
es.onmessage = e => {
  S = JSON.parse(e.data); render();
  // 主持人連結加 &test=1 直接進測試模式（仍需主持人 token）
  if (!autoTestStarted && S.phase === 'lobby' && !S.test_mode &&
      new URLSearchParams(location.search).get('test') === '1') {
    autoTestStarted = true;
    act('start_test_mode');
  }
};
es.onerror = () => { document.getElementById('headinfo').textContent = '連線中斷，自動重連中…'; };
</script>""" + _FX + """</body></html>"""

PLAYER_HTML = """<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>玩家加入｜跨年同樂活動</title><style>""" + _CSS + """
body{padding:1rem;max-width:560px;margin:0 auto}
#buzz{width:100%;height:62vh;min-height:62vh;font-size:2.7rem;border-radius:1.6rem;color:#fff;font-weight:950;
background:radial-gradient(circle at 50% 32%,#ff8a75,#e53935 62%,#b71c1c);
border:3px solid rgba(255,209,102,.85);text-shadow:0 3px 10px rgba(0,0,0,.45);touch-action:manipulation}
#buzz.open{animation:buzzpulse .85s ease-out infinite}
/* 手機幾乎只有搶答鈕：播放全在電視，玩家眼睛盯電視、手按大鈕。
   buzz-focus＝大廳/答題/揭曉（隱藏派對標題與大排行榜，只留一行資訊＋大鈕＋迷你比分）；
   settlement-view＝回合結算/最終頒獎（恢復完整結算，隱藏搶答鈕與迷你比分）。 */
#gamebox{display:flex;flex-direction:column;gap:.55rem}
#buzzwrap{margin:0}
#miniscore{text-align:center;font-weight:950;font-size:1.05rem;padding:.45rem .5rem;
border-radius:999px;background:rgba(5,10,36,.72);border:1.5px solid var(--line)}
body.buzz-focus{padding:.55rem .65rem}
body.buzz-focus #gamebox{height:calc(100dvh - 1.1rem)}
body.buzz-focus #partyhead,body.buzz-focus #boardcard,
body.buzz-focus #qprompt{display:none}
body.buzz-focus #topcard{display:flex;align-items:center;gap:.45rem;flex-wrap:nowrap;
overflow:hidden;padding:.45rem .6rem;border-radius:.9rem;text-align:left;
font-size:.88rem;line-height:1.25}
body.buzz-focus #who{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0}
body.buzz-focus #who .avatar{width:1.6rem;height:1.6rem;font-size:1rem}
body.buzz-focus #qinfo{white-space:nowrap;font-size:.92rem;font-weight:900}
body.buzz-focus #status{white-space:nowrap;margin:0;font-weight:900;color:var(--gold)}
body.buzz-focus #buzzwrap{flex:1;display:flex;min-height:62vh}
body.buzz-focus #buzz{height:auto;flex:1;font-size:clamp(2.6rem,12vw,4rem)}
/* 搶到的人要在手機作答（四選一/輸入）：大鈕縮小讓作答區完整露出 */
body.buzz-focus.answering #gamebox{height:auto;min-height:calc(100dvh - 1.1rem)}
body.buzz-focus.answering #buzzwrap{flex:none;min-height:0}
body.buzz-focus.answering #buzz{min-height:16vh;height:16vh;font-size:1.8rem}
body.settlement-view #buzzwrap,body.settlement-view #miniscore{display:none}
#buzz:disabled{background:linear-gradient(180deg,#26306e,#141d4d);color:var(--muted);
border-color:var(--line);text-shadow:none}
#buzz.mine{background:radial-gradient(circle at 50% 32%,#7dffb0,#17a34a 65%,#0b6e31);
color:#fff;border-color:var(--gold);animation:pop .45s ease-out}
table{width:100%;border-collapse:collapse}td{padding:.4rem;border-bottom:1px solid var(--line)}
.row{display:flex;gap:.6rem;flex-wrap:wrap;align-items:center;margin:.6rem 0}
input,select{width:100%;margin:.3rem 0 .8rem;font-size:1.1rem}

.avatar{display:inline-flex;align-items:center;justify-content:center;width:2.2rem;height:2.2rem;border-radius:50%;font-size:1.35rem;vertical-align:middle;position:relative;flex:none}
.avatar .acc{position:absolute;right:-.35rem;bottom:-.35rem;font-size:.8rem}
.avatar-grid{display:grid;grid-template-columns:repeat(5,1fr);gap:.5rem;margin:.4rem 0 .9rem}
.avatar-grid button{padding:.45rem .1rem;border-radius:.9rem;font-size:1.9rem;line-height:1.15;background:#ffffff14;border:2px solid transparent;color:#1c2340}
.avatar-grid button small{display:block;font-size:.78rem;font-weight:900;color:#1c2340;text-shadow:0 1px 0 rgba(255,255,255,.55)}
.avatar-grid button.sel{border-color:var(--gold);box-shadow:0 0 0 2px var(--gold),0 0 16px #f5b30166;transform:scale(1.06)}
.scorebar{height:.7rem;border-radius:.35rem;background:#ffffff26;overflow:hidden;margin:.5rem auto;max-width:320px}
.scorebar i{display:block;height:100%;width:0;border-radius:.35rem;transition:width .9s ease}
.team-red .scorebar i{background:linear-gradient(90deg,#ff8a75,#e53935)}
.team-blue .scorebar i{background:linear-gradient(90deg,#7cc4ff,#1e88e5)}
.teamcard{position:relative}
.teamcard.overtaking{animation:overtakeglow 1.2s ease-in-out 2}
@keyframes overtakeglow{0%,100%{transform:scale(1)}50%{transform:scale(1.06);box-shadow:0 0 34px var(--gold)}}
.floatpoints{position:absolute;right:.8rem;top:.4rem;font-weight:950;font-size:1.5rem;color:var(--gold);animation:floatup 1.6s ease-out forwards;pointer-events:none}
@keyframes floatup{from{opacity:0;transform:translateY(10px)}25%{opacity:1}to{opacity:0;transform:translateY(-34px)}}
.overtake-banner{text-align:center;font-size:clamp(1.8rem,5vw,3rem);font-weight:950;color:var(--gold);animation:pop .5s ease-out;margin:.6rem 0}
@media (prefers-reduced-motion:reduce){.teamcard.overtaking,.floatpoints,.overtake-banner{animation:none}.scorebar i{transition:none}}
</style></head><body>
<div id="partyhead" style="text-align:center"><div class="party-title"><span class="title-emoji">🎆</span> 跨年紅藍大對決</div><div class="party-sub">猜台劇 × 猜歌・新年派對遊戲秀</div><span class="ny-badge ny-year"></span></div>
<div class="card" id="joinbox">
  <label>房間碼</label><input id="room" autocomplete="off">
  <label>暱稱</label><input id="nick" maxlength="20" placeholder="大家怎麼叫你">
  <label>選一個搞笑動物大頭貼</label>
  <div class="avatar-grid" id="avatargrid"></div>
  <div id="teamwrap"><label>選擇隊伍（紅隊或藍隊）</label>
  <div class="row" id="teambtns" style="display:grid;grid-template-columns:1fr 1fr"></div></div>
  <button id="joinbtn" style="width:100%;font-size:1.2rem">加入遊戲</button>
  <p class="muted" id="joinmsg"></p>
</div>
<div id="gamebox" style="display:none">
  <div class="card" id="topcard" style="text-align:center">
    <div id="who" class="muted"></div>
    <div id="qinfo" class="big"></div>
    <p id="qprompt" class="muted"></p>
    <p id="status"></p>
  </div>
  <div class="card" id="answerbox" style="display:none;text-align:center">
    <h3 id="answertitle">📱 請作答</h3>
    <div id="options" style="display:grid;gap:.6rem"></div>
    <div id="inputwrap" style="display:none">
      <input id="answerinput" placeholder="輸入答案（劇名／歌名＋歌手）" autocomplete="off"
        style="width:100%;font-size:1.2rem;padding:.7rem">
      <button id="answersubmit" class="good" style="width:100%;font-size:1.2rem;margin-top:.6rem">送出答案</button>
    </div>
    <p id="answermsg" class="muted"></p>
  </div>
</div>
<script>
const esc = s => String(s ?? '').replace(/[&<>"']/g,
  c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const params = new URLSearchParams(location.search);
let room = (params.get('room') || localStorage.getItem('nyq_room') || '').toUpperCase();
let token = localStorage.getItem('nyq_token') || '';
let selectedTeam = '';
let selectedAvatar = localStorage.getItem('nyq_avatar') || '';
function avatarHtml(emoji, bg, acc) {
  return '<span class="avatar" style="background:' + esc(bg || '#888') + '">' +
    esc(emoji || '🐾') + (acc ? '<span class="acc">' + esc(acc) + '</span>' : '') + '</span>';
}
document.getElementById('room').value = room;
async function loadLobby() {
  room = document.getElementById('room').value.trim().toUpperCase();
  if (!room) return;
  const r = await fetch('/api/lobby?room=' + encodeURIComponent(room));
  const d = await r.json();
  const msg = document.getElementById('joinmsg');
  if (!d.ok) { msg.textContent = d.error; return; }
  msg.textContent = d.bank_title || '';
  if (d.avatars && d.avatars.length) {
    if (!d.avatars.some(a => a.id === selectedAvatar))
      selectedAvatar = d.avatars[Math.floor(Math.random() * d.avatars.length)].id;
    document.getElementById('avatargrid').innerHTML = d.avatars.map(a =>
      '<button type="button" class="' + (a.id === selectedAvatar ? 'sel' : '') +
      '" style="background:' + esc(a.bg) + '" aria-label="' + esc(a.name) +
      '" onclick="selectedAvatar=\\'' + a.id + '\\';localStorage.setItem(\\'nyq_avatar\\',selectedAvatar);loadLobby()">' +
      a.emoji + '<small>' + esc(a.name) + ' ' + esc(a.accessory || '') + '</small></button>').join('');
  }
  document.getElementById('teamwrap').style.display = d.mode === 'team' ? '' : 'none';
  if (!d.teams.some(t => t.id === selectedTeam)) selectedTeam = d.teams.length ? d.teams[0].id : '';
  document.getElementById('teambtns').innerHTML = d.teams.map(t =>
    '<button type="button" class="team-' + esc(t.color || '') + '" data-team="' + t.id + '"' +
    ' style="background:var(--tc,#555);color:#fff;font-weight:900;text-shadow:0 2px 6px rgba(0,0,0,.55);font-size:1.3rem;padding:1rem;' +
    (t.id === selectedTeam ? 'outline:4px solid var(--accent)' : 'filter:saturate(.72) brightness(.82)') + '"' +
    ' onclick="selectedTeam=\\'' + t.id + '\\';loadLobby()">' +
    (t.color === 'red' ? '🔴 ' : t.color === 'blue' ? '🔵 ' : '') +
    esc(t.name) + '（' + esc(t.color_label || '') + '）</button>').join('');
}
document.getElementById('room').addEventListener('change', loadLobby);
loadLobby();
document.getElementById('joinbtn').onclick = async () => {
  room = document.getElementById('room').value.trim().toUpperCase();
  const r = await fetch('/api/player/join', {method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({room_code: room,
      nickname: document.getElementById('nick').value,
      team_id: selectedTeam, avatar: selectedAvatar || undefined})});
  const d = await r.json();
  if (!d.ok) { document.getElementById('joinmsg').textContent = d.error; return; }
  token = d.player_token;
  localStorage.setItem('nyq_token', token);
  localStorage.setItem('nyq_room', room);
  startEvents();
};
let es = null, lastFxKey = '';
function startEvents() {
  if (es) es.close();
  es = new EventSource('/api/events?role=player&token=' + encodeURIComponent(token));
  es.onmessage = e => render(JSON.parse(e.data));
}
let lastAnswerKey = '';
async function submitAnswer(text) {
  const r = await fetch('/api/player/answer', {method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({player_token: token, answer: text})});
  const d = await r.json();
  document.getElementById('answermsg').textContent =
    d.ok ? '✅ 已送出，看電視等結算' : (d.error || '送出失敗');
}
function renderAnswerBox(S) {
  const box = document.getElementById('answerbox');
  const mine = S.phase === 'playing' && S.me && S.answering_open;
  box.style.display = mine ? '' : 'none';
  if (!mine) { lastAnswerKey = ''; return; }
  const submitted = S.me.submitted ? '已送出' : null;
  document.getElementById('answertitle').textContent = submitted
    ? '📱 你已作答'
    : (S.answer_format === 'choice' ? '📱 四選一，請點答案' : '📱 輸入題，請打答案');
  const key = (S.question ? S.question.question_id : '') + '|' +
    S.answer_format + '|' + (submitted || '');
  if (key === lastAnswerKey) return;
  lastAnswerKey = key;
  const optBox = document.getElementById('options');
  const inputWrap = document.getElementById('inputwrap');
  document.getElementById('answermsg').textContent = submitted ? '✅ 已送出，看電視等結算' : '';
  if (submitted) { optBox.innerHTML = ''; inputWrap.style.display = 'none'; return; }
  if (S.answer_format === 'choice') {
    inputWrap.style.display = 'none';
    optBox.innerHTML = (S.me.options || []).map((o, i) =>
      '<button class="secondary" style="font-size:1.25rem;padding:1rem" ' +
      'onclick="submitAnswer(this.dataset.v)" data-v="' + esc(o) + '">' +
      'ABCD'[i] + '. ' + esc(o) + '</button>').join('');
  } else {
    optBox.innerHTML = '';
    inputWrap.style.display = '';
    const input = document.getElementById('answerinput');
    input.value = ''; input.focus();
    document.getElementById('answersubmit').onclick = () => submitAnswer(input.value);
    input.onkeydown = e => { if (e.key === 'Enter') submitAnswer(input.value); };
  }
}
// 底部一行紅藍迷你比分（答題時取代大排行榜，眼睛盯電視）。
// data-anim-score 用獨立的 mini: key，與結算 teamcard 的 team: key 分開，
// 兩邊各自滾動數字、互不吃掉對方的 prevScores；迷你比分不在 .teamcard 內，
// animateScores 的 closest('.teamcard') 為 null 時本來就安全跳過飄字/分數條。
function miniScoreHtml(S) {
  const anim = (key, score) => '<span data-anim-score="mini:' + key +
    '" data-score="' + score + '">' + score + '</span>';
  if (S.mode === 'team' && S.leaderboard.length === 2) {
    const rows = S.teams.map(t =>
      S.leaderboard.find(r => r.entity_id === t.id));
    if (rows[0] && rows[1]) {
      const dot = r => r.color === 'red' ? '🔴' : r.color === 'blue' ? '🔵' : '⚪';
      return dot(rows[0]) + ' ' + esc(rows[0].name) + ' ' +
        anim(rows[0].entity_id, rows[0].score) + ' ・ ' +
        anim(rows[1].entity_id, rows[1].score) + ' ' +
        esc(rows[1].name) + ' ' + dot(rows[1]);
    }
  }
  return '🏆 你的分數 ' + anim(S.me.entity_id, S.me.score);
}
function render(S) {
  if (!S.me) {  // token 失效（伺服器重啟等），回到加入畫面
    document.body.classList.remove('buzz-focus', 'settlement-view', 'answering');
    document.body.dataset.phase = '';
    document.getElementById('joinbox').style.display = '';
    document.getElementById('gamebox').style.display = 'none';
    loadLobby();
    return;
  }
  // 手機幾乎只有搶答鈕：大廳/答題/揭曉進 buzz-focus（大鈕＋一行資訊＋迷你比分），
  // 回合結算/最終頒獎進 settlement-view（恢復完整結算/排行榜/獎項，隱藏大鈕）。
  const focus = ['lobby', 'playing', 'revealed'].includes(S.phase);
  const settlement = ['round_end', 'finished'].includes(S.phase);
  document.body.dataset.phase = S.phase;
  document.body.classList.toggle('buzz-focus', focus);
  document.body.classList.toggle('settlement-view', settlement);
  document.body.classList.toggle('answering',
    S.phase === 'playing' && !!S.answering_open);
  document.getElementById('joinbox').style.display = 'none';
  document.getElementById('gamebox').style.display = '';
  document.getElementById('who').innerHTML =
    avatarHtml(S.me.avatar_emoji, S.me.avatar_bg) + ' ' + esc(S.me.nickname) + ' <span class="chip team-' + esc(S.me.entity_color || '') + '">' +
    esc(S.me.entity_name) + (S.me.entity_color_label ? '・' + esc(S.me.entity_color_label) : '') +
    '</span>';
  const q = S.question;
  document.getElementById('qinfo').textContent =
    S.phase === 'lobby' ? '等待主持人開始…'
    : S.phase === 'finished' ? '🏆 遊戲結束'
    : S.phase === 'round_end' ? '📊 回合 ' + S.settlement_round + ' 結算'
    : q && focus ? (q.reserve ? '備用・' : '') + q.type_label
    : q ? (q.reserve ? '備用加賽' : '回合 ' + q.round) + '・' + q.type_label : '';
  document.getElementById('qprompt').textContent =
    S.phase === 'revealed' && S.revealed_answer ? '✅ 答案：' + S.revealed_answer
    : q ? q.prompt + '（答：' + q.answer_parts.join('＋') + '）看投影幕線索！' : '';
  const status = document.getElementById('status');
  status.textContent = S.phase !== 'playing'
    ? (focus ? (S.phase === 'lobby' ? '看電視大廳' : '看電視揭曉') : S.message)
    : S.me.submitted ? '✅ 已作答'
    : S.answering_open ? '📱 作答開放中！'
    : S.countdown_seconds > 0 ? '⏳ 倒數中，看電視…'
    : '看電視線索';
  renderAnswerBox(S);
  const fxKey = S.phase;
  if (fxKey !== lastFxKey) {
    if (S.phase === 'finished' && lastFxKey) celebrate('champion');
    lastFxKey = fxKey;
  }
}
// ---- 計分動畫：數字滾動、飄字、反超提示（伺服器分數為準）----
const prevScores = {}; let lastOvertakeSeq = 0;
const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)').matches;
function animateScores(root) {
  (root || document).querySelectorAll('[data-anim-score]').forEach(el => {
    const key = el.dataset.animScore, to = +el.dataset.score;
    const from = prevScores[key];
    const bar = el.closest('.teamcard') &&
      el.closest('.teamcard').querySelector('.scorebar i');
    if (bar) bar.style.width = el.dataset.bar + '%';
    if (from === undefined || from === to || reducedMotion) {
      el.textContent = to;
    } else {
      const t0 = performance.now(), dur = 900;
      const step = now => {
        const k = Math.min(1, (now - t0) / dur);
        el.textContent = Math.round(from + (to - from) * (1 - Math.pow(1 - k, 3)));
        if (k < 1) requestAnimationFrame(step);
      };
      requestAnimationFrame(step);
      const card = el.closest('.teamcard');
      if (card && to !== from) {
        const f = document.createElement('span');
        f.className = 'floatpoints';
        f.textContent = (to > from ? '+' : '') + (to - from);
        card.appendChild(f); setTimeout(() => f.remove(), 1700);
      }
    }
    prevScores[key] = to;
  });
}
function overtakeBanner(S) {
  const o = S.last_overtake;
  if (!o || o.seq === lastOvertakeSeq) return '';
  lastOvertakeSeq = o.seq;
  let text = '';
  if (o.team && o.team.type === 'overtake')
    text = '🔥 反超！' + esc(o.team_name || '') + ' 領先！';
  else if (o.team && o.team.type === 'tie')
    text = '🤝 追平了！兩隊同分！';
  else if (o.team && o.team.type === 'lead')
    text = '🚀 ' + esc(o.team_name || '') + ' 取得領先！';
  else if (o.player && o.player.type === 'overtake')
    text = '👤 個人排名反超：' + esc(o.player_name || '') + '！';
  if (text && typeof celebrate === 'function') celebrate('buzz');
  return text ? '<div class="overtake-banner">' + text + '</div>' : '';
}
function awardsHtml(S, final) {
  const a = (S.settlement && S.settlement.awards) || S.awards;
  if (!a) return '';
  const names = list => list.map(m => avatarHtml(m.avatar_emoji, m.avatar_bg) + ' ' + esc(m.nickname) +
    '（' + esc(m.team_name || '') + '）').join('、') || '—';
  const fastest = a.fastest.length
    ? names(a.fastest) + '・最快 ' +
      (a.fastest[0].best_reaction_ms / 1000).toFixed(2) + ' 秒' +
      (a.fastest[0].best_question_answer
        ? '（題目：' + esc(a.fastest[0].best_question_answer) + '）' : '')
    : '尚無答對紀錄';
  return '<h3>' + ('🏅 正式頒獎') + '</h3>' +
    '<table>' +
    '<tr><td>🏆 MVP</td><td>' + names(a.mvp) + '</td>' +
    '<td style="text-align:right;font-weight:900">' +
    (a.mvp.length ? a.mvp[0].score + ' 分' : '') + '</td></tr>' +
    '<tr><td>⚡ 搶答王</td><td colspan="2">' + fastest + '</td></tr>' +
    '<tr><td>🥬 菜逼八</td><td>' + names(a.lowest) +
    '，頒發新鮮菜一顆，補充元氣明年再戰！</td>' +
    '<td style="text-align:right;font-weight:900">' +
    (a.lowest.length ? a.lowest[0].score + ' 分' : '') + '</td></tr>' +
    '</table>';
}
function settlementHtml(S) {
  const st = S.settlement; if (!st) return versusHtml(S);
  const teamCard = t => '<div class="teamcard team-' + esc(t.color || '') + '">' +
    '<div class="tname"><span class="dot"></span>' + esc(t.name) + '（' +
    esc(t.color_label || '') + '）</div>' +
    '<div class="tscore" data-anim-score="team:' + t.entity_id +
    '" data-score="' + t.score + '" data-bar="' +
    (Math.max(...st.teams.map(x => x.score), 1) > 0
      ? Math.round(t.score / Math.max(...st.teams.map(x => x.score), 1) * 100)
      : 0) + '">' + t.score + '</div><div class="scorebar"><i></i></div>' +
    '<p class="muted">本回合 ' + (t.round_score >= 0 ? '+' : '') +
    t.round_score + ' 分</p><table>' +
    (t.members.length ? t.members.map((m, i) =>
      '<tr><td>' + (i + 1) + '. ' + avatarHtml(m.avatar_emoji, m.avatar_bg) + ' ' + esc(m.nickname) + '</td>' +
      '<td style="text-align:right">本回合 ' +
      (m.round_score >= 0 ? '+' : '') + m.round_score + '</td>' +
      '<td style="text-align:right;font-weight:900">' +
      '<span data-anim-score="member:' + m.player_id + '" data-score="' + m.score +
      '">' + m.score + '</span> 分</td></tr>').join('')
      : '<tr><td class="muted">尚無成員</td></tr>') +
    '</table></div>';
  return '<h3 style="text-align:center">📊 ' +
    (S.phase === 'finished' ? '最終結算' : '回合 ' + st.round + ' 結算') +
    '</h3><div class="versus">' +
    st.teams.map(teamCard).join('<div class="vs">VS</div>') +
    '</div><h3>👤 個人排名</h3><table>' +
    st.players.map((m, i) => '<tr><td>' + (i + 1) + '</td><td>' +
      avatarHtml(m.avatar_emoji, m.avatar_bg) + ' ' + esc(m.nickname) + '（' + esc(m.team_name || '') +
      '）</td><td style="text-align:right;font-weight:900">' +
      '<span data-anim-score="rank:' + m.player_id + '" data-score="' + m.score +
      '">' + m.score + '</span> 分</td></tr>').join('') + '</table>' +
    (S.phase === 'finished' ? awardsHtml(S, true) : '');
}
function versusHtml(S) {
  if (S.mode !== 'team' || S.leaderboard.length !== 2) {
    return '<table>' + S.leaderboard.map(r =>
      '<tr><td>' + esc(r.name) + '</td><td style="text-align:right;font-weight:900">' +
      r.score + '</td></tr>').join('') + '</table>';
  }
  const rows = S.teams.map(t => S.leaderboard.find(r => r.entity_id === t.id));
  const top = Math.max(rows[0].score, rows[1].score);
  const card = r => '<div class="teamcard team-' + esc(r.color || '') +
    (r.score === top && rows[0].score !== rows[1].score ? ' leading' : '') + '">' +
    '<div class="tname"><span class="dot"></span>' + esc(r.name) +
    '（' + esc(r.color_label || '') + '）</div>' +
    '<div class="tscore" data-anim-score="team:' + r.entity_id +
    '" data-score="' + r.score + '" data-bar="' +
    (top > 0 ? Math.round(r.score / top * 100) : 0) + '">' + r.score +
    '</div><div class="scorebar"><i></i></div>' +
    (r.score === top && rows[0].score !== rows[1].score ? '<span class="leadbadge">領先</span>' : '') +
    '</div>';
  return '<div class="versus">' + card(rows[0]) + '<div class="vs">VS</div>' + card(rows[1]) + '</div>' +
    (rows[0].score === rows[1].score ? '<p class="muted" style="text-align:center">目前平手</p>' : '');
}
if (token) startEvents();  // 斷線重連：以 localStorage 的 token 恢復身分
</script>""" + _FX + """</body></html>"""


if __name__ == "__main__":
    main()
