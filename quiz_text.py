"""答案文字處理：拆答案、判斷輸入題對錯、把歌詞裡的歌名遮掉。

伺服器（server.py）與下載腳本（scripts/download_media.py）共用，只用標準函式庫。
"""
import math
import re
import unicodedata

# 歌手的常見別名（英文名、綽號）。輸入題打其中一種就算歌手答對；
# 題庫答案本身就有中英文兩種寫法時（例：LBI利比）會自動拆開，不必列在這裡。
ARTIST_ALIASES = {
    "周杰倫": ["Jay Chou", "Jay", "周董"], "五月天": ["Mayday"],
    "林俊傑": ["JJ Lin", "JJ"], "蔡依林": ["Jolin Tsai", "Jolin"],
    "孫燕姿": ["Stefanie Sun", "Sun Yanzi"],
    "張惠妹": ["A-Mei", "阿妹", "阿密特", "Amit"],
    "梁靜茹": ["Fish Leong"], "王力宏": ["Leehom Wang", "Wang Leehom", "Leehom"],
    "陶喆": ["David Tao"], "潘瑋柏": ["Will Pan", "Wilber Pan"],
    "羅志祥": ["Show Lo", "小豬"], "楊丞琳": ["Rainie Yang", "Rainie"],
    "王心凌": ["Cyndi Wang", "Cyndi"], "張韶涵": ["Angela Chang", "Angela Zhang"],
    "蕭亞軒": ["Elva Hsiao", "Elva"], "蕭敬騰": ["Jam Hsiao", "老蕭"],
    "林宥嘉": ["Yoga Lin", "Yoga"], "田馥甄": ["Hebe Tien", "Hebe"],
    "鄧紫棋": ["G.E.M."], "陳奕迅": ["Eason Chan", "Eason"],
    "莫文蔚": ["Karen Mok"], "蔡健雅": ["Tanya Chua", "Tanya"],
    "范瑋琪": ["Christine Fan", "范范"], "戴佩妮": ["Penny Tai"],
    "盧廣仲": ["Crowd Lu"], "徐佳瑩": ["LaLa Hsu", "LaLa"],
    "韋禮安": ["WeiBird", "William Wei"], "郭靜": ["Claire Kuo"],
    "曹格": ["Gary Chaw"], "方大同": ["Khalil Fong"], "周興哲": ["Eric Chou"],
    "畢書盡": ["Bii"], "告五人": ["Accusefive"], "茄子蛋": ["EggPlantEgg"],
    "蘇打綠": ["Sodagreen", "魚丁糸"], "飛輪海": ["Fahrenheit"],
    "大嘴巴": ["Da Mouth"], "動力火車": ["Power Station"], "信樂團": ["Shin"],
    "伍佰": ["Wu Bai"], "張震嶽": ["A-Yue", "阿嶽"], "宇宙人": ["Cosmos People"],
    "滅火器": ["Fire EX"], "八三夭": ["831"], "玖壹壹": ["911"],
    "美秀集團": ["Amazing Show"], "麋先生": ["Mixer"],
    "草東沒有派對": ["No Party For Cao Dong", "草東"],
    "溫蒂漫步": ["Wendy Wander"], "拍謝少年": ["Sorry Youth"],
    "李榮浩": ["Li Ronghao", "Ronghao Li"], "薛之謙": ["Joker Xue"],
    "黃明志": ["Namewee"], "黃鴻升": ["Alien Huang", "小鬼"],
    "炎亞綸": ["Aaron Yan"], "曾沛慈": ["Pets Tseng"], "林依晨": ["Ariel Lin"],
    "丁噹": ["Della"], "楊宗緯": ["Aska Yang"], "光良": ["Michael Wong"],
    "劉若英": ["Rene Liu", "奶茶"], "任賢齊": ["Richie Jen", "小齊"],
    "周華健": ["Wakin Chau", "Emil Chau"], "江蕙": ["Jody Chiang", "二姐"],
    "嚴爵": ["Yen-j"], "卓文萱": ["Genie Chuo"],
    "米津玄師": ["Kenshi Yonezu"], "中島美嘉": ["Mika Nakashima"],
    "宇多田ヒカル": ["宇多田光", "Utada Hikaru", "Hikaru Utada"],
    "いきものがかり": ["生物股長", "Ikimonogakari"], "優里": ["Yuuri"],
    "少女時代": ["Girls' Generation", "SNSD"], "東方神起": ["TVXQ"],
    "BTS": ["防彈少年團"], "PSY": ["鳥叔"], "Taylor Swift": ["泰勒絲"],
    "Lady Gaga": ["女神卡卡"], "Justin Bieber": ["小賈斯汀"],
    "Bruno Mars": ["火星人布魯諾", "火星人"], "Ed Sheeran": ["紅髮艾德"],
    "Adele": ["愛黛兒"], "Coldplay": ["酷玩樂團"], "Maroon 5": ["魔力紅"],
    "Linkin Park": ["聯合公園"], "Katy Perry": ["凱蒂佩芮"],
    "OneRepublic": ["共和世代"], "Imagine Dragons": ["謎幻樂團"],
    "Billie Eilish": ["怪奇比莉"], "Charlie Puth": ["查理普斯"],
    "Dua Lipa": ["杜娃黎波"], "Shakira": ["夏奇拉"], "Miley Cyrus": ["麥莉希拉"],
}
_CJK = r"\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af々"
_BRACKETS = re.compile(r"[（(]([^）)]*)[）)]")
_NOTE = re.compile(r"\b(?:ver|version|op|ed|feat|ft|live|remix)\b", re.I)


def split_answer(answer):
    """《歌名》—歌手 → (歌名, 歌手)；台劇答案沒有歌手，回傳 (劇名, "")。"""
    m = re.match(r"《(.+)》(?:\s*—\s*(.+))?$", answer.strip())
    return (m.group(1), m.group(2) or "") if m else (answer.strip(), "")


def artist_names(artist):
    return [a.strip().lower() for a in
            re.split(r"[、,&]|\bfeat\.?|\bft\.?", artist, flags=re.I)
            if a.strip()]


def fold_accents(text):
    """é → e、ñ → n；只處理拉丁字母，不動日文濁音與韓文。"""
    return "".join(unicodedata.normalize("NFD", c)[0]
                   if "\u00c0" <= c <= "\u024f" else c for c in str(text or ""))


def norm(text):
    return re.sub(r"[\W_]", "", fold_accents(text)).lower()


def _script_parts(name):
    """中英文混寫的名稱拆成中文段與英文段；只有一種文字時不拆。"""
    cjk = "".join(re.findall(f"[{_CJK}]+", name))
    latin = norm(re.sub(f"[{_CJK}]+", "", name))
    if len(cjk) < 2 or len(latin) < 3 or not re.search(r"[a-z]", latin):
        return []
    return [cjk.lower(), latin]


def name_variants(name, artist=False):
    """同一個名稱可接受的寫法（正規化後）：全名、去括號、括號內譯名、中／英文段。"""
    outside = _BRACKETS.sub(" ", name)
    out = [norm(name), norm(outside), *_script_parts(outside)]
    for inside in _BRACKETS.findall(name):
        # 括號內是另一種文字的譯名才算；「2005 ver.」「咒術迴戰 OP」這類附註不算
        other_script = bool(re.search(f"[{_CJK}]", inside)) \
            != bool(re.search(f"[{_CJK}]", outside))
        if other_script and not _NOTE.search(inside) \
                and not (artist and re.search(f"[{_CJK}]", inside)):
            out.append(norm(inside))
    return list(dict.fromkeys(v for v in out if v))


def artist_variants(artist):
    out = []
    aliases = {k.lower(): v for k, v in ARTIST_ALIASES.items()}
    for one in artist_names(artist):
        base = _BRACKETS.sub("", one).strip()
        out += name_variants(one, artist=True)
        out += [norm(a) for a in aliases.get(base, [])]
    return list(dict.fromkeys(out))


def _lcs(a, b):
    row = [0] * (len(b) + 1)
    for ca in a:
        prev = 0
        for j, cb in enumerate(b, 1):
            prev, row[j] = row[j], prev + 1 if ca == cb else max(row[j], row[j - 1])
    return row[-1]


def similarity(a, b):
    """兩段文字依序相同的字數，占較長那段的比例。"""
    return _lcs(a, b) / max(len(a), len(b)) if a and b else 0.0


def _find_artist(raw, variants, ratio):
    """在輸入文字裡找歌手，回傳命中的那段文字（正規化）；沒有回傳 None。"""
    typed = norm(raw)
    words = re.findall(r"[a-z0-9]+", fold_accents(raw).lower())
    runs = {"".join(words[i:j]) for i in range(len(words))
            for j in range(i + 1, len(words) + 1)}
    for v in sorted(variants, key=len, reverse=True):
        if re.search(f"[{_CJK}]", v):
            if v in typed:
                return v
        elif v in runs or (len(v) >= 5 and v in typed):
            return v  # 英文名要整個字相同，避免 Jay 對到別的單字的一部分
    for v in variants:  # 打錯一個字也算（例：周傑倫）
        if len(v) < 3 or not re.search(f"[{_CJK}]", v):
            continue
        for i in range(len(typed) - len(v) + 1):
            window = typed[i:i + len(v)]
            if similarity(window, v) >= ratio:
                return window
    return None


def title_variants(answer, accepted=()):
    title, artist = split_answer(answer)
    names = artist_variants(artist) if artist else []
    out = name_variants(title)
    for text in accepted:
        other = split_answer(text)[0]
        clean = norm(other)
        for n in sorted(names, key=len, reverse=True):
            clean = clean.replace(n, "") if clean != n else clean
        out += [v for v in name_variants(other) if clean == norm(other)]
        out.append(clean)
    return list(dict.fromkeys(v for v in out if v))


def grade(text, answer, accepted=(), ratio=0.6, other_titles=frozenset(),
          also_artists=()):
    """輸入題自動判定，回傳 (歌名或劇名對不對, 歌手對不對)。

    打對 ratio（預設 6 成）的字就算對；但完整打出題庫裡另一首歌的歌名時算錯，
    避免「想見你」「想念你」這種只差一個字的歌互相過關。
    also_artists：翻唱歌的原唱，打原唱也算答對歌手。
    """
    title, artist = split_answer(answer)
    artist = "、".join([artist, *also_artists]) if artist else artist
    targets = title_variants(answer, accepted)
    typed = norm(text)
    if not typed:
        return False, False
    hit = _find_artist(text, artist_variants(artist), ratio) if artist else None
    rest = typed.replace(hit, "", 1) if hit else typed
    for name in artist_names(artist) if hit else []:  # 合唱歌手全打出來時一併去掉
        rest = rest.replace(norm(name), "", 1)
    chunks = [norm(c) for c in re.split(
        rf"[/,，、;；—–_《》|]+|(?<=[{_CJK}])\s+|\s+(?=[{_CJK}])", text)]
    texts = [t for t in dict.fromkeys([typed, rest, *chunks]) if t]
    if typed not in targets and rest not in targets and any(
            c in other_titles and c not in targets and c != hit for c in chunks):
        return False, bool(hit)  # 一次列好幾首歌名碰運氣，不算對
    if any(t in targets for t in texts):
        # 歌手名剛好等於歌名（同名專輯曲）時，只打一次就只算歌名
        return True, bool(hit) and not (typed == hit and typed in targets)
    if rest in other_titles or typed in other_titles:
        return False, bool(hit)
    ok = any(similarity(t, target) >= ratio - 1e-9
             for t in texts if t != hit for target in targets)
    return ok, bool(hit)


_SAME = {c: group for group in ("你妳", "台臺", "著着", "痴癡", "菸煙", "鋪舖",
                                "硃朱", "裡裏", "才纔", "擱搁") for c in group}


def _title_pieces(title):
    """歌名裡一出現就等於露答案的片段：各種寫法的全名，以及 6 成以上的連續字。"""
    out = set()
    for v in name_variants(title):
        unit = next((v[:n] for n in range(1, len(v) + 1)
                     if len(v) % n == 0 and v[:n] * (len(v) // n) == v), v)
        out |= {v, unit} if len(unit) > 1 else {v}
        if re.search(f"[{_CJK}]", v):
            size = max(2, math.ceil(len(unit) * .6))
            out |= {unit[i:i + size] for i in range(len(unit) - size + 1)}
    return sorted(out, key=len, reverse=True)


def hide_title(line, title):
    """歌詞裡出現歌名（或歌名的大部分）時以 ○ 取代，避免題目直接露答案。"""
    for piece in _title_pieces(title):
        pattern = r"[\W_]*".join(
            f"[{_SAME[c]}]" if c in _SAME else re.escape(c) for c in piece)
        if not re.search(f"[{_CJK}]", piece):
            pattern = rf"(?<![A-Za-z]){pattern}(?![A-Za-z])"
        line = re.sub(pattern, "○" * len(piece), line, flags=re.I)
    return line
