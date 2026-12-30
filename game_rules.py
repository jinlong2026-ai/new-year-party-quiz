"""遊戲規則：可調整的數值與計分公式（純函式，不碰遊戲狀態）。

主持人可在大廳的「規則設定」直接改，改過的值存在 settings.local.json（不進 repo）；
要改預設值就改下面這張表。
"""
import json

# key: (預設值, 最小, 最大, 說明)；布林值沒有上下限
SETTINGS = {
    "question_seconds": (30, 5, 120, "每題播放／歌詞顯示秒數"),
    "reveal_seconds": (60, 5, 180, "解答播放秒數上限"),
    "reveal_idle_seconds": (15, 3, 120, "沒有解答影音時停留秒數"),
    "play_full": (True, None, None, "全員答完也要等題目播完才公布"),
    "replay_gap": (3, 0, 30, "有人沒答時，幾秒後重播一次"),
    "auto_next": (False, None, None, "解答播完自動進下一題"),
    "shuffle": (True, None, None, "每次開局題目順序隨機"),
    "match_percent": (60, 30, 100, "輸入題打對幾 % 算對"),
    "speed_percent": (50, 0, 300, "速度加分上限（題目分數的 %）"),
    "first_bonus": (50, 0, 1000, "第 1 名答對加分"),
    "second_bonus": (40, 0, 1000, "第 2 名答對加分"),
    "third_bonus": (30, 0, 1000, "第 3 名答對加分"),
    "fourth_bonus": (20, 0, 1000, "第 4 名答對加分"),
    "fifth_bonus": (10, 0, 1000, "第 5 名答對加分"),
    "artist_bonus": (100, 0, 1000, "輸入題答對歌手加分"),
    "hint_percent": (50, 0, 100, "看提示後答對拿幾 % 分數"),
    "hint_vote_percent": (50, 0, 99, "超過幾 % 的人同意就顯示提示"),
    "leave_grace": (60, 5, 600, "手機斷線幾秒後從名單移除"),
}
PLACE_KEYS = ("first_bonus", "second_bonus", "third_bonus", "fourth_bonus",
              "fifth_bonus")


def default_settings():
    return {key: spec[0] for key, spec in SETTINGS.items()}


def clean_settings(values):
    """檢查設定值，不合法就丟 ValueError。"""
    out = {}
    for key, value in values.items():
        if key not in SETTINGS:
            raise ValueError(f"沒有這個設定：{key}")
        default, low, high, label = SETTINGS[key]
        if isinstance(default, bool):
            if not isinstance(value, bool):
                raise ValueError(f"{label} 只能是開或關")
        elif isinstance(value, bool) or not isinstance(value, int) \
                or not low <= value <= high:
            raise ValueError(f"{label} 須為 {low}～{high} 的整數")
        out[key] = value
    return out


def load_settings(path):
    settings = default_settings()
    if path is None:
        return settings
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        return {**settings, **clean_settings(saved)}
    except FileNotFoundError:
        return settings
    except (OSError, ValueError, AttributeError) as exc:
        print(f"⚠️ {path.name} 讀取失敗，改用預設規則：{exc}")
        return settings


def score_submissions(base, submissions, settings):
    """算每個人這題的得分。

    歌名（或劇名）答對：題目分數＋速度加分（越快越多，最少 0），看提示後才答對則打折；
    再加前五名獎勵。輸入題答對歌手另外加分，只答對歌手也拿得到。
    submissions: {player_id: {title_ok, artist_ok, hinted, reaction_ms}}
    """
    window = settings["question_seconds"] * 1000
    correct = [pid for pid, s in submissions.items() if s["title_ok"]]
    correct.sort(key=lambda pid: submissions[pid]["reaction_ms"])
    places = {pid: settings[key] for pid, key in zip(correct, PLACE_KEYS)}
    out = {}
    for pid, sub in submissions.items():
        points = 0
        if sub["title_ok"]:
            left = max(0.0, 1 - sub["reaction_ms"] / window)
            points = base * (1 + settings["speed_percent"] / 100 * left)
            if sub["hinted"]:
                points = points * settings["hint_percent"] / 100
            points += places.get(pid, 0)
        if sub["artist_ok"]:
            points += settings["artist_bonus"]
        out[pid] = round(points)
    return out
