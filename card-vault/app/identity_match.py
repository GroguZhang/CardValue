# -*- coding: utf-8 -*-
"""identity_match.py (v2) —— 球星卡八维铁壁身份判定与卡淘原生召回词引擎。

核心原则：
  卡片正反面录入的 7 项客观事实（year_set, player, card_type, parallel, card_number, serial, is_auto/grader）
  是 100% 准确的真值。宁可报「暂无同款成交（保留人工估值）」，也绝不允许：
    1) 把别的特卡（如 Clutch Gene / Stars）或 Base 基卡混进目标特卡（如 Moment in Time）；
    2) 把别的特卡混进 Base 基卡平行折；
    3) 把同颜色同分母下的异种表面纹理（波纹 Wave / 熔岩 Lava / 篮球皮 / 变形虫 Mojo / 几何 Geometric /
       碎冰 Ice / 小钻 Mini-Diamond / 脉冲 Pulsar 等）混进纯正镜面折（如 True Blue / Silver Prizm）；
    4) 把标有不同卡号（#xxx 或字母前缀码）的异卡混进来。
"""
import re
import unicodedata

# ---------------------------------------------------------------- 1. 表面纹理工艺组（严格互斥）
# 注意："true_color"（正蓝/正金/纯色镜面折）不属于特殊花纹，它的核心特征是【不带任何下列花纹词】！
TEXTURE_GROUPS = {
    "wave":         ("raywave", "ray wave", "wave", "波纹", "水波", "浪花", "光波"),
    "lava":         ("lava", "熔岩", "岩浆"),
    "ball_skin":    ("basketball refractor", "basketball prizm", "tennis refractor",
                     "篮球皮", "球皮", "球纹", "网球纹"),
    "mojo":         ("mojo", "变形虫", "回纹"),
    "geometric":    ("geometric", "几何"),
    "sparkle":      ("white sparkle", "blue sparkle", "gold sparkle", "red sparkle", "sparkle", "speckle",
                     "白闪", "碎闪", "闪点", "闪粉", "星光折", "碎钻折", "碎点折", "点点折"),
    "shimmer":      ("shimmer", "闪光折", "微光", "拉丝折", "雨点折"),
    "pulsar":       ("pulsar", "disco", "脉冲", "泡泡折", "圈折", "圆点折"),
    "cracked_ice":  ("cracked ice", "pink ice", "blue ice", "red ice", "green ice", "orange ice", "pandora",
                     "purple ice", "碎冰", "粉碎冰", "蓝碎冰", "冰折", "冰裂", "潘多拉折", "潘多拉"),
    "mini_diamond": ("mini-diamond", "mini diamond", "minidiamond", "小钻", "细钻", "迷你钻", "蓝细折", "细折", "菱格折"),
    "hyper":        ("hyper", "超折纹"),
    "dragon":       ("dragon scale", "choice dragon", "dragon", "龙鳞", "龙纹"),
    "checker":      ("x-fractor", "xfractor", "checkerboard", "x折", "方格折", "棋盘"),
    "tricolor":     ("tricolor", "tri-color", "france flag", "red white blue", "red white orange",
                     "三色", "法国旗", "法国国旗", "红白蓝", "红白橙"),
    "foil":         ("foilboard", "rainbow foil", "green foil", "purple foil", "gold foil", "blue foil",
                     "粉箔", "紫箔", "绿箔", "金箔", "蓝箔", "彩虹箔", "纸折"),
    "laser_scope":  ("laser", "velocity", "scope", "seismic", "激光", "镭射", "瞄准镜", "地震折"),
    "tiger_camo":   ("tiger stripe", "tiger prizm", "zebra", "peacock", "camo", "虎纹", "斑马折", "斑马纹", "孔雀", "迷彩"),
    "logo_par":     ("logo prizm", "logo refractor", "logo折", "队标折", "队徽折"),
    "porcelain":    ("porcelain", "blue_porcelain", "青花瓷"),
}
_PORCELAIN_SOLO_COLORS = {"blue"}

# 场地平行变体（Topps Chrome Tennis 基卡 #1-#200 的球场变体：国内卖家在 Center Court 几何折标题中 95% 省略英文 Center Court；
# 因此若卡片是 Center Court/Grass Court/Clay Court，不强求标题必写该词，但若本卡不是场地折而标题明确写场地折则拦截）
_COURT_PARALLEL_SUBSETS = {"center court", "grass court", "clay court"}

# 颜色家族（独立于纹理维度核对）
COLOR_FAMILIES = {
    "superfractor": ("superfractor", "超级折", "超折"),
    "black":        ("black", "黑折", "黑金", "黑波", "黑几何", "黑冰", "黑版", "正黑"),
    "gold":         ("gold", "金折", "大金折", "正金", "金波", "金几何", "金冰", "金版", "琥珀金"),
    "red":          ("red", "红折", "正红", "大红折", "红波", "红几何", "红冰", "红版"),
    "orange":       ("orange", "橙折", "橘折", "正橙", "橙波", "橙几何", "橙冰", "橙版"),
    "green":        ("green", "绿折", "正绿", "绿波", "绿几何", "绿冰", "绿版", "绿箔", "祖母绿", "emerald"),
    "aqua":         ("aqua", "水蓝折", "水蓝", "水波蓝", "湖水蓝", "浅蓝折", "浅蓝", "蓝绿折", "水绿折"),
    "teal":         ("teal", "青折", "湖蓝"),
    "blue":         ("true blue", "blue", "正蓝折", "真蓝折", "蓝折", "蓝波", "蓝几何", "蓝冰", "蓝熔岩",
                     "蓝碎闪", "蓝碎钻", "蓝细折", "深蓝折", "天蓝折", "蓝版", "正蓝", "真蓝"),
    "purple":       ("purple", "紫折", "正紫", "紫波", "紫几何", "紫冰", "紫版", "紫箔"),
    "pink":         ("pink", "粉折", "正粉", "粉冰", "粉碎冰", "粉波", "粉几何", "粉版"),
    "magenta":      ("magenta", "品红", "洋红"),
    "yellow":       ("yellow", "黄折", "黄几何"),
    "white":        ("white prizm", "white refractor", "white wave", "白折", "白版", "正白折", "白波纹折"),
    "platinum":     ("platinum", "白金折", "铂金折", "白金"),
    "bronze":       ("bronze", "brown", "铜折", "古铜", "棕平行", "棕折"),
    "silver":       ("silver prizm", "silver refractor", "silver wave", "silver geometric", "silver mojo",
                     "正银折", "银折", "银版", "银变形虫", "银shimmer", "银格子折", "原折", "银波纹", "银几何", "基础折"),
}

_SOLO_CJK_COLOR = {
    "black": "黑", "red": "红", "orange": "橙", "gold": "金",
    "green": "绿", "blue": "蓝", "purple": "紫", "pink": "粉", "yellow": "黄", "white": "白",
}
_CJK_COLOR_NOISE = (
    "掘金", "金州", "紫金", "绿军", "绿衫", "红魔", "红军", "蓝军", "蓝月亮", "蓝黑军", "红黑军", "红白军", "拜仁慕尼黑", "慕尼黑",
    "黑曼巴", "黑马", "定金", "押金", "佣金", "金额", "金牌", "金球", "金靴", "金童", "黄金", "黄蜂",
    "红牛", "红土", "蓝天", "绿茵", "粉墨", "粉丝", "大真金白银", "小真金白银", "大真金", "小真金",
    "蓝宝石", "皇马", "白衣", "明白", "彩虹折射", "彩虹折", "雷霸龙",
)

# ---------------------------------------------------------------- 2. 子系列 / 特卡（Insert / Subset）双语库
# 覆盖全库 150 张卡全部专有子系列 + 卡淘高频干扰特卡（用于 Base 基卡反向拦截）
SUBSET_ALIASES = {
    "moment in time":       ("moment in time", "moment intime", "永恒瞬间", "时刻特卡", "时刻"),
    "clutch gene":          ("clutch gene", "关键基因", "基因特卡", "大心脏"),
    "stars_insert":         ("stars 特卡", "特卡 stars", "stars insert", "topps stars", "chrome stars", "update stars", " stars "),
    "all kings":            ("all kings", "all-kings", "all king", "all-king", "王者特卡", "扑克王", "梅花k"),
    "solus":                ("solus", "孤身迎战", "孤身奋战", "孤胆"),
    "alter ego":            ("alter ego", "第二人格", "化身特卡"),
    "daily dribble":        ("daily dribble", "the daily dribble", "每日运球", "日报特卡", "每日篮球"),
    "youthquake":           ("youthquake", "青春风暴", "青年风暴"),
    "aces":                 ("aces", "ace签", "ace特卡", "王牌特卡", "扑克牌特卡", "扑克特卡"),
    "game set match":       ("game set match", "gamesetmatch", "决胜盘"),
    "center court":         ("center court", "centre court", "中央球场", "中心球场"),
    "grass court":          ("grass court", "草地折", "草场"),
    "clay court":           ("clay court", "红土折"),
    "1980 topps":           ("1980 topps", "45th anniversary", "45周年", "1980复古", "80复古", "80bk", "复古特卡"),
    "1981-82 topps":        ("1981-82 topps", "1981 topps", "81-82", "81复古", "1981复古", "81br", "复古签", "签字卡签 复古", "签字 复古", "复古卡", "mojo折 复古"),
    "electrified":          ("electrified", "闪电特卡"),
    "world cup trophy":     ("world cup trophy", "大力神杯"),
    "national pride":       ("national pride", "队徽", "队标"),
    "stainless stars":      ("stainless stars", "stainless", "铁板", "不锈钢"),
    "ucl icons":            ("ucl icons", "icons insert", "欧冠偶像"),
    "ultimate showdown":    ("ultimate showdown", "showdown", "巅峰对决"),
    "off-season":           ("off-season", "year 24"),
    "chromographs":         ("chromographs", "chromograph", "星座签", "色谱签"),
    "sky write":            ("sky write", "sky-write", "sky white", "天空签", "天际签", "云端签", "飞升签", "云层"),
    "illustrious ink":      ("illustrious ink", "illustrious", "水彩签"),
    "virtuoso":             ("virtuoso",),
    "peerless":             ("peerless signatures", "peerless", "举世无双"),
    "excellence":           ("excellence autographs", "excellence"),
    "crown jewels":         ("crown jewels", "皇冠宝石"),
    "signature salutes":    ("signature salutes", "致敬签"),
    "royal rookie":         ("royal rookie showcase", "royal rookie"),
    "rise to fame":         ("rise to fame",),
    "future stars":         ("future stars", "future star", "未来之星"),
    "final exam":           ("final exam",),
    "shadow signatures":    ("shadow signatures", "暗影签"),
    "baseline autographs":  ("baseline autographs", "baseline", "底线签"),
    "international ink":    ("international ink",),
    "signature swatches":   ("signature swatches",),
    "treasured signatures": ("treasured signatures",),
    "graphite signatures":  ("graphite signatures",),
    "gold framed":          ("gold framed", "金框签", "金框"),
    "memorabilia autographs": ("memorabilia autographs",),
    "rookie jersey autographs": ("rookie jersey autographs", "rja", "rpa", "新秀rpa", "球衣签", "patch签"),
    "zodiac":               ("zodiac", "生肖签", "生肖"),
    "booklet":              ("booklet", "小书卡", "小书", "书卡", "双联书"),
    "infinity":             ("infinity", "无限系列"),
    "triumph":              ("triumph",),
    # ---- 高频市场干扰特卡（防止混入 Base 基卡或其他特卡）----
    "helix":                ("helix", "螺旋特卡"),
    "instinct":             ("instinct", "本能特卡", "本能反应"),
    "kaboom":               ("kaboom", "爆炸特卡"),
    "downtown":             ("downtown", "城市特卡"),
    "manga":                ("manga", "漫画特卡"),
    "color blast":          ("color blast", "colour blast", "彩爆"),
    "blank slate":          ("blank slate", "白板特卡"),
    "stained glass":        ("stained glass", "彩绘玻璃", "花窗"),
    "my house":             ("my house", "我的主场"),
    "net marvels":          ("net marvels", "漫威特卡"),
    "hard wired":           ("hard wired",),
    "unstoppable":          ("unstoppable",),
    "top of the world":     ("top of the world",),
    "prized footballers":   ("prized footballers",),
    "inspirational":        ("inspirational", "座右铭"),
    "captured":             ("captured", "定格瞬间", "抓拍特卡"),
    "radiating rookies":    ("radiating rookies",),
    "let's go":             ("let's go", "lets go"),
    "superfly":             ("superfly",),
    "night moves":          ("night moves",),
    "aurora":               ("aurora", "极光特卡"),
    "genesis":              ("genesis", "创世纪"),
    "the man":              ("the man", "大佬特卡"),
    "extravagance":         ("extravagance", "奢华签"),
}

# Select 层级隔离（Concourse ≠ Premier Level ≠ Courtside ≠ Mezzanine）
SELECT_LEVELS = {
    "concourse": ("concourse", "一层", "看台"),
    "premier":   ("premier level", "premier", "二层"),
    "courtside": ("courtside", "场边", "三层"),
    "mezzanine": ("mezzanine", "夹层"),
}

# 用于从未知 card_type 动态剥离非子系列通用词
_GENERIC_CARDTYPE_WORDS = {
    "base", "set", "card", "cards", "rc", "rookie", "insert", "parallel", "numbered", "unnumbered",
    "refractor", "prizm", "auto", "autograph", "autographs", "on", "on-card", "sticker", "patch",
    "relic", "jersey", "prime", "rpa", "ssp", "sp", "case", "hit", "1st", "chrome", "finest",
    "sapphire", "gem", "mint", "psa", "bgs", "pcg", "sgc", "cgc", "raw", "finish", "variation",
    "image", "acetates", "acetate", "die", "cut", "die-cut", "dual", "hand", "drawn", "sketch",
    "original", "artist", "club", "king", "ex", "rr",
    "true", "blue", "red", "gold", "green", "orange", "purple", "pink", "black", "silver", "white",
    "yellow", "magenta", "aqua", "teal", "bronze", "platinum", "emerald", "ruby", "sepia", "negative",
    "wave", "raywave", "lava", "mojo", "geometric", "sparkle", "shimmer", "pulsar", "disco", "ice",
    "cracked", "mini", "diamond", "diamonds", "hyper", "dragon", "checkerboard", "xfractor",
    "tricolor", "france", "flag", "foil", "foilboard", "rainbow", "laser", "velocity", "scope",
    "tiger", "zebra", "camo", "mosaic", "masterpiece", "booklet", "metal", "emblem", "zodiac",
    "speckle", "pandora", "brown", "logo", "field", "level", "courtside", "concourse", "premier", "mezzanine", "choice",
}

_CARDNUM_PREFIX_RE = re.compile(r"^\s*#?\s*([A-Za-z0-9]{2,5})\s*-\s*([A-Za-z0-9]{1,5})\s*$")
_PURE_NUM_RE = re.compile(r"^\s*#?\s*(\d{1,4})\s*$")


def _fold(text):
    s = unicodedata.normalize("NFKD", str(text or ""))
    return "".join(ch for ch in s if not unicodedata.combining(ch))


def _g(card, key, default=""):
    try:
        if key in card.keys():
            return card[key]
    except AttributeError:
        if isinstance(card, dict):
            return card.get(key, default)
    return default


def _hit(low_text, alias):
    a = str(alias or "").lower()
    if not a:
        return False
    if a.startswith(" ") or a.endswith(" "):
        return a.strip() in low_text and bool(re.search(rf"(?<![a-z]){re.escape(a.strip())}(?![a-z])", low_text))
    if a.isascii() and re.fullmatch(r"[a-z0-9]+", a) and len(a) <= 5:
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(a)}(?![a-z0-9])", low_text))
    return a in low_text


def _strip_noise_for_color(title, card=None):
    t = _fold(title).lower()
    for w in _CJK_COLOR_NOISE:
        t = t.replace(w, " ")
    if card is not None:
        p_raw = _fold(_g(card, "player") or "").lower()
        for part in re.findall(r"[a-z]{3,}|[\u4e00-\u9fff]{2,}", p_raw):
            t = t.replace(part, " ")
        # 防止带撇号球员名（如达龙-福克斯 De'Aaron Fox）里的 '红/白/金' 字误触单字颜色（但品红折的 '品红' 仍在前面先由 COLOR_FAMILIES 匹配）
        if "福克斯" in t:
            t = t.replace("达龙-福克斯", " ").replace("达龙·福克斯", " ").replace("福克斯", " ")
        ys = _fold(_g(card, "year_set") or "").lower()
        if "sapphire" in ys or "蓝宝石" in ys:
            t = t.replace("sapphire", " ").replace("蓝宝石", " ")
    return t


def parse_denoms_in_title(title, allow_year_serial=None):
    """提取标题中出现的所有限量分母集合。allow_year_serial 用于支持棒球 /2026 金平行。"""
    t = str(title or "")
    out = set()
    if re.search(r"one\s*of\s*one|1\s*of\s*1|\b1\s*/\s*1\b|\b01\s*/\s*01\b|\b1\s*编\b", t, re.I):
        out.add(1)
    for pat in (r"(?<!\d)(?:\d{1,4}\s*)?/\s*(\d{1,4})\b",
                r"(?<!\d)(?:\d{1,4}\s*)?of\s*(\d{1,4})\b",
                r"(?<!\d)(\d{1,4})\s*编"):
        for m in re.finditer(pat, t, re.I):
            # 排除卖家末尾箱位/货架号（如 '/瑕疵见详图/16942苏打一/61'、'/21004闵舒鑫/2' 或末尾 '/54'）
            if pat.endswith(r"\b") and "of" not in pat:
                prefix_part = t[max(0, m.start() - 18):m.start()]
                raw_match = m.group(0)
                if not re.match(r"^\d", raw_match.strip()):
                    COMMON_BARE_DENOMS = {1, 3, 5, 8, 10, 12, 15, 20, 25, 30, 35, 49, 50, 65, 75, 88, 99, 100, 125, 149, 150, 175, 199, 225, 249, 250, 275, 299, 349, 399, 499}
                    cand_d = int(m.group(1))
                    # 凡前面是代卖斜杠货号（如 /20961wph/5、/16942苏打一/61）或末尾裸 /2~/9 无『编』字，一律剥离！
                    if (
                        re.search(r"[\u4e00-\u9fff]$", prefix_part)
                        or re.search(r"/\d{4,}[A-Za-z0-9\u4e00-\u9fff_\-]*$", prefix_part)
                        or (cand_d <= 9 and m.end() >= len(t.rstrip()) - 2 and cand_d != allow_year_serial)
                        or (m.end() >= len(t.rstrip()) - 2 and cand_d not in COMMON_BARE_DENOMS and cand_d != allow_year_serial)
                    ):
                        continue
            den = int(m.group(1))
            if den == allow_year_serial:
                out.add(den)
            elif not (1900 <= den <= 2099) and 1 <= den <= 3999:
                out.add(den)
    return out


def denom_of(card):
    """从卡片 serial（兜底 card_type）提取限量分母。排除宝可梦/TCG 集合卡号（如 #094/175）。"""
    sport_ys = ("%s %s" % (_g(card, "sport") or "", _g(card, "year_set") or "")).lower()
    is_tcg = any(k in sport_ys for k in ("宝可", "pokemon", "ptcg", "one piece", "航海王", "游戏王", "yugioh"))
    for raw in (_g(card, "serial"), _g(card, "card_type")):
        s = str(raw or "").strip()
        if not s or s in ("无编", "待查", "待查背面", "N/A"):
            continue
        if is_tcg:
            # TCG 集合编号形如 #094/175 或 094/175，不是球星卡限量分母
            s_clean = re.sub(r"#?\s*0\d{2}\s*/\s*\d{2,3}\b|#\s*\d{1,3}\s*/\s*\d{2,3}\b", " ", s)
            if raw is _g(card, "card_type"):
                s = s_clean
            elif re.match(r"^#?0\d{1,3}/\d{2,3}$", s):
                continue
        if re.search(r"one\s*of\s*one|1\s*of\s*1|\b0?1\s*/\s*0?1\b", s, re.I):
            return 1
        m = re.search(r"(?:\d{1,4}\s*)?/\s*(\d{1,4})\b", s)
        if m:
            d = int(m.group(1))
            # 棒球 Topps Gold Parallel 是 /2026（或对应年份）限量编！card.serial 明确写了 0149/2026 时它是真限量
            if raw is _g(card, "serial") and re.match(r"^\d{1,4}/\d{4}$", s):
                return d
            if not (1900 <= d <= 2099) and 1 <= d <= 3999:
                return d
        m = re.search(r"(\d{1,4})\s*编", s)
        if m:
            d = int(m.group(1))
            if not (1900 <= d <= 2099):
                return d
    return None


def detect_textures(text, card=None):
    """返回文本命中的表面纹理集合（如 {'wave'}, {'lava'}, {'geometric'}）。"""
    clean = _strip_noise_for_color(text, card)
    # 剥离 Panini Mosaic 产品线名避免误判成 mojo/mosaic 纹理
    if card is not None and "mosaic" in _fold(_g(card, "year_set") or "").lower():
        clean = clean.replace("mosaic", " ")
    hits = set()
    for grp, toks in TEXTURE_GROUPS.items():
        if any(_hit(clean, a) for a in toks):
            hits.add(grp)
    return hits


def detect_colors(text, card=None, include_silver=True):
    """返回文本命中的颜色集合（如 {'blue'}, {'gold'}）。"""
    clean = _strip_noise_for_color(text, card)
    hits = set()
    scan_for_fams = clean.replace("品红折", " magenta ").replace("品红", " magenta ").replace("洋红折", " magenta ").replace("洋红", " magenta ")
    for col, toks in COLOR_FAMILIES.items():
        if col == "silver" and not include_silver:
            continue
        if any(_hit(scan_for_fams, a) for a in toks):
            hits.add(col)
    for col, ch in _SOLO_CJK_COLOR.items():
        if ch in scan_for_fams:
            hits.add(col)
    if len(hits) > 1 and "silver" in hits:
        # 例如「蓝折 折射」同时命中了 blue 和 silver(折射)，有具体颜色时去掉泛词 silver
        if not any(_hit(clean, s_tok) for s_tok in ("silver", "银折", "银波纹")):
            hits.discard("silver")
    return hits


def detect_subsets(text):
    """返回文本命中的已知子系列/特卡集合。"""
    low = " " + _fold(text).lower() + " "
    found = set()
    for canon, aliases in SUBSET_ALIASES.items():
        if any(_hit(low, a) for a in aliases):
            found.add(canon)
    # 防止 'Stainless Stars' 的尾巴 ' stars ' 同时触发 'stars_insert' 造成子集假双要求
    if "stainless stars" in found or "future stars" in found:
        found.discard("stars_insert")
    return found


def _extract_dynamic_subset_tokens(card_type):
    """兜底：当卡片的专有子系列不在内置词典里时，从 card_type 剥离通用词后提取专有英文词。"""
    ct = _fold(card_type or "")
    ct = re.sub(r"\([^)]*\)|（[^）]*）|/\s*\d+|\b\d+\b", " ", ct)
    words = [w.lower() for w in re.findall(r"[A-Za-z]{4,}", ct) if w.lower() not in _GENERIC_CARDTYPE_WORDS]
    return tuple(dict.fromkeys(words))


def describe(card):
    """完整解析一张在库卡片的身份指纹（供同款硬判定与前端展示）。"""
    ct = str(_g(card, "card_type") or "").strip()
    par = str(_g(card, "parallel") or "").strip()
    cn_raw = str(_g(card, "card_number") or "").strip().lstrip("#")
    if not cn_raw:
        # 自动兜底提取写在 card_type 里的卡号（如 'Rookie Card #136 (PSA 10 GEM MINT)'）
        m_cn = re.search(r"#\s*([A-Za-z0-9]{1,5}(?:-[A-Za-z0-9]{1,5})?)\b", ct)
        if m_cn:
            cn_raw = m_cn.group(1)
    ys = str(_g(card, "year_set") or "").strip()
    sport_ys = ("%s %s" % (_g(card, "sport") or "", ys)).lower()
    is_tcg = any(k in sport_ys for k in ("宝可", "pokemon", "ptcg", "one piece", "航海王", "游戏王", "yugioh"))
    is_auto = bool(int(_g(card, "is_auto") or 0)) or bool(
        re.search(r"(?:签字|卡签|亲签|直签|贴纸签|\bauto\b|autograph|chromographs|signatures?)",
                  "%s %s" % (ct, par), re.I)
    )

    # 评级壳信息兜底识别（即使 grade_score==0，只要 card_type 写了 PSA 10 / PCG 9 也能准确识别）
    grader = str(_g(card, "grader") or "").strip().upper()
    if grader in ("RAW", "裸卡", "NONE"):
        grader = ""
    try:
        grade_score = float(_g(card, "grade_score") or 0)
    except (TypeError, ValueError):
        grade_score = 0.0
    if not grader or grade_score <= 0:
        m_slab = re.search(r"(?<![A-Za-z])(PSA|BGS|SGC|CGC|PCG|ACE|CCG|CSG|TAG)\s*[:：#\-]?\s*(10|[1-9](?:\.[05])?)(?![0-9.])",
                           "%s %s" % (ct, par), re.I)
        if m_slab:
            grader = grader or m_slab.group(1).upper()
            if grade_score <= 0:
                grade_score = float(m_slab.group(2))

    # 1) 子系列 / 特卡身份
    subsets = detect_subsets(ct) | detect_subsets(par)
    dyn_tokens = () if subsets else _extract_dynamic_subset_tokens(ct)
    # 判断是否纯正卡（Base 平行或纯 Base；Center Court / Grass Court 属于基卡场地平行变体而非独立特卡）
    non_court_subsets = subsets - _COURT_PARALLEL_SUBSETS
    is_insert = bool(non_court_subsets or dyn_tokens or re.search(r"\binsert\b|特卡|case\s*hit", "%s %s" % (ct, par), re.I))

    # Select 层级
    select_level = ""
    if "select" in ys.lower():
        low_cp = ("%s %s" % (ct, par)).lower()
        for lv, toks in SELECT_LEVELS.items():
            if any(k in low_cp for k in toks):
                select_level = lv
                break

    # 2) 纹理与颜色
    # 关键修复：当 parallel 是泛词（refractor / prizm / base / ""）时，优先提取 card_type 里的具体颜色与纹理，
    # 绝不允许泛词 parallel='refractor' 把 Blue Geometric / Tricolor / Choice Dragon 误盖成 silver 银折！
    par_low = par.strip().lower()
    par_is_generic = par_low in ("", "base", "refractor", "prizm", "silver", "serialized", "none", "rr") or (
        bool(re.match(r"^base\b", par_low)) and not bool(re.search(r"(foil|wave|ice|sparkle|diamond)", par_low))
    )
    tex = detect_textures(par, card) | detect_textures(ct, card)
    # Donruss Optic Choice Dragon 在国内卡淘 99% 直接写「粉龙鳞折 / 龙鳞折」（Optic 只有唯一一种龙鳞平行），剥离 Select 层级外的 choice 噪声
    ct_for_col = ct
    for sub_canon in subsets:
        for al in SUBSET_ALIASES.get(sub_canon, ()):
            ct_for_col = re.sub(re.escape(al), " ", ct_for_col, flags=re.I)

    ct_cols = detect_colors(ct_for_col, card, include_silver=False)
    par_cols = set() if (par_low in ("", "rr", "none", "blue_porcelain") or par_low.startswith("base")) else detect_colors(par, card, include_silver=False)
    if any(x in ("%s %s" % (ct_for_col, par)).lower() for x in ("red/blue", "blue/black", "black/white")):
        ct_cols = set()
        par_cols = set()
    # Choice Dragon 粉龙鳞在国内标题多直接写「Choice 龙鳞折」而不写「粉」字，由 dragon 纹理单独锁定即可；三色折 Tricolor (如 Red White Orange / Red White Blue) 同理整体作为 tricolor，不拆散成单色要求
    if "dragon" in tex:
        ct_cols.discard("pink")
    if "tricolor" in tex:
        ct_cols = set()
        par_cols = set()

    if ct_cols or par_cols:
        cols = par_cols | ct_cols
    elif tex & {"tricolor", "dragon", "sparkle", "porcelain", "logo_par"}:
        # 三色折 / 龙鳞折 / 白闪折 / 青花瓷 / 队标折本身就是特殊花纹折，不是银折！
        cols = set()
    elif "white" in ("%s %s" % (ct, par)).lower():
        cols = {"white"}
    elif par_low in ("refractor", "silver", "silver prizm", "silver refractor") or (
        par_low == "prizm" and "choice" not in ct.lower() and not is_insert and not is_auto
    ):
        # 确实是无具体颜色的基础银折（注：2024/2026 Topps Chrome Tennis 无编 Geometric Refractor Auto 本身是几何底纹签，不强绑银色）
        if is_auto and "geometric" in tex:
            cols = set()
        else:
            cols = {"silver"}
    elif not is_insert and not is_auto and not is_tcg and not any(x in ("%s %s" % (ct, par)).lower() for x in ("red/blue", "blue/black", "black/white")) and re.search(r"\b(silver|银折|refractor)\b", "%s %s" % (ct, par), re.I):
        cols = {"silver"}
    else:
        cols = set()

    if len(cols) > 1 and "silver" in cols:
        cols.discard("silver")

    # 双人/多人卡标记
    player_str = str(_g(card, "player") or "")
    is_multi_player = ("/" in player_str and "frodo" not in player_str.lower() and "jean grey" not in player_str.lower()) or ("dual" in ct.lower())

    # 卡号形态：字母前缀码（MT-2 / 80BK-51）vs 纯数字（251）
    m_pref = _CARDNUM_PREFIX_RE.match(cn_raw)
    code_cardnum = ("%s-%s" % (m_pref.group(1).upper(), m_pref.group(2).upper())) if m_pref else ""
    m_num = _PURE_NUM_RE.match(cn_raw)
    pure_num = m_num.group(1).lstrip("0") or "0" if m_num else ""

    den = denom_of(card)
    primary_subset = sorted(subsets)[0] if subsets else (" ".join(dyn_tokens) if dyn_tokens else "")
    primary_tex = sorted(tex)[0] if tex else ("true_color" if ("true " in ("%s %s" % (ct, par)).lower() and cols) else "")
    primary_col = sorted(cols)[0] if cols else ""

    return {
        "insert": primary_subset,
        "subsets": subsets,
        "dyn_tokens": dyn_tokens,
        "is_insert": is_insert,
        "is_tcg": is_tcg,
        "grader": grader,
        "grade_score": grade_score,
        "select_level": select_level,
        "textures": tex,
        "parallel_group": primary_tex or primary_col,
        "colors": cols,
        "color": primary_col,
        "denom": den,
        "is_auto": is_auto,
        "is_multi_player": is_multi_player,
        "card_number": cn_raw,
        "code_cardnum": code_cardnum,
        "pure_num": pure_num,
    }


def _check_card_number_conflict(d, title):
    """提取成交标题中的显式卡号，若明确写出别的卡号（且标题中未命中本卡卡号）则一票否决。"""
    t = str(title or "")
    # 1) 显式 #123 数字卡号（若标题已明确写出 #<本卡号>，则末尾附加的 #1/#2 必为卖家序号，不判冲突）
    if d["pure_num"]:
        explicit_nums = []
        for m in re.finditer(r"#\s*0*(\d{1,4})(?![0-9/#\-A-Za-z])", t):
            pos = m.start()
            before = t[max(0, pos - 4):pos]
            if "】" in before or "]" in before:
                continue
            explicit_nums.append(m.group(1).lstrip("0") or "0")
        if explicit_nums and (d["pure_num"] not in explicit_nums):
            return False, "wrong_card_number"
    # 2) 字母连字符卡号（如 MT-2, AT-FPO, CA-IJC），排除年份 2025-26 / 25-26 与常见非卡号词
    _SKIP_CODES = {"ON-CARD", "NON-AUTO", "IN-PERSON", "DIE-CUT", "MINI-DIAMOND", "TRI-COLOR", "X-MEN", "X-FRACTOR"}
    for m in re.finditer(r"(?<![A-Za-z0-9])([A-Za-z]{2,4}-\d{1,4}|[A-Za-z]{2,4}-[A-Za-z]{2,4})(?![A-Za-z0-9])", t):
        code = m.group(1).upper()
        if code in _SKIP_CODES:
            continue
        # 排除紧跟在中文后的卖家货架/箱位号（如 '「纯稚666壹」1115捺紋' 无连字符，但如 '专收必备-A1' 或末尾货号）
        if m.start() > 0 and re.search(r"[\u4e00-\u9fff」】）\)]$", t[:m.start()]) and code != d["code_cardnum"]:
            continue
        # 排除卖家末尾货号（如 11.19-体彩、TQ-Z04 常出现在标题最后 15 个字符内且不在库前缀集合）
        if m.start() > len(t) - 16 and code != d["code_cardnum"]:
            continue
        if d["code_cardnum"] and code != d["code_cardnum"]:
            return False, "wrong_card_number"
        if d["pure_num"]:
            # 本卡是纯数字正卡（如 #251），标题却出现了 MT-2 / YQ-AK 等特卡编码
            return False, "wrong_card_number"
    return True, ""


def identity_match(card, title):
    """八维核心身份硬判定（子系列/特卡 + 表面纹理 + 颜色 + 分母 + 卡号冲突 + Select层级）。
    返回 (ok: bool, reason: str)。
    """
    t = str(title or "").strip()
    if not t:
        return False, "empty_title"
    d = describe(card)
    low_t = _fold(t).lower()

    # ---- 1) 卡号显式冲突一票否决 ----
    ok_cn, why_cn = _check_card_number_conflict(d, t)
    if not ok_cn:
        return False, why_cn

    # ---- 2) 子系列 / 特卡 vs Base 基卡 双向死锁 ----
    title_subsets = detect_subsets(t)
    code_hit = bool(d["code_cardnum"] and re.search(
        rf"(?<![A-Za-z0-9]){re.escape(d['code_cardnum'])}(?![A-Za-z0-9])", t, re.I
    ))

    if d["subsets"]:
        # 书卡 (Booklet / 小书) 是物理双联形态，绝不允许因同时包含系列名 infinity 就放行非书卡单页卡！
        if "booklet" in d["subsets"] and "booklet" not in title_subsets and not code_hit:
            return False, "missing_booklet"
        req_subsets = d["subsets"] - _COURT_PARALLEL_SUBSETS - ({"infinity"} if "booklet" in d["subsets"] else set())
        if req_subsets and not (req_subsets & title_subsets) and not code_hit:
            # 豁免 1：超高端天然签字盒（Eminence / Immaculate / National Treasures / Impeccable / Flawless / Noir / Graphite）
            # 限量签字卡国内卖家常省去英文子系列名（如只写「2022 Eminence 范德萨 卡签 /10」或「2026 Graphite 弗雷希 签字」）；
            # 豁免 2：中国体育凌云 Future Star / 生肖等，卖家写缩写 FS 或直接写签字+分母
            ys_low = _fold(_g(card, "year_set") or "").lower()
            ultra_auto = (
                d["is_auto"]
                and not title_subsets
                and (
                    (d["denom"] is not None and d["denom"] <= 75 and any(
                        u in ys_low for u in ("eminence", "immaculate", "national treasures", "impeccable", "flawless", "noir", "museum", "royalty", "inception")
                    ))
                    or ("graphite" in ys_low and d["subsets"] == {"graphite signatures"})
                    or ("bowman" in ys_low and d["subsets"] == {"final exam"})
                    or ("future stars" in d["subsets"] and bool(re.search(r"\bfs\b", low_t)))
                )
            )
            # Topps Now 休赛期即时卡（如 LeBron Off-Season Year 24 #OS3）：国内卖家标题常译为「第24赛季 / 前往...开启」，不写英文 Off-Season
            topps_now_os = ("topps now" in ys_low and "off-season" in d["subsets"] and not title_subsets and ("24赛季" in t or "休赛" in t or "topps now" in low_t))
            if not ultra_auto and not topps_now_os:
                return False, "subset_mismatch"
        # 即使命中或场地折豁免，也绝不允许标题同时是另一个无关特卡（例如标题写 Clutch Gene / Youthquake / Aces）
        conflict_subs = title_subsets - d["subsets"]
        # 2025 无限系列 (Infinity) 书卡标题中同时出现 'Infinity' 与 '小书/Booklet' 属于系列名+卡种共存，非异种特卡冲突
        if "booklet" in d["subsets"] and "infinity" in _fold(_g(card, "year_set") or "").lower():
            conflict_subs.discard("infinity")
        if conflict_subs:
            return False, "subset_conflict"
    elif d["dyn_tokens"]:
        # 未收录专有子系列词（如 Triumph）：无签字或非高端低编签必须命中至少一个专有词或卡号
        if not any(tok in low_t for tok in d["dyn_tokens"]) and not code_hit:
            if not (d["is_auto"] and d["denom"] is not None and d["denom"] <= 25):
                return False, "subset_mismatch"
    else:
        # 本卡是纯正卡（Base / 正卡平行折，无任何特卡子系列名）
        # 严禁混入任何已知特卡（如 Clutch Gene / Stars / Moment in Time / Center Court / Grass Court）！
        if title_subsets:
            return False, "insert_in_base"
        # 无签字正卡平行折：标题若明确写「特卡 / insert / case hit」（排除「特折」）同样拦截
        if not d["is_auto"]:
            clean_ins = t.replace("特折", " ")
            if re.search(r"特卡|\binsert\b|case\s*hit", clean_ins, re.I):
                # White Sparkle / Choice Dragon 等正卡 SSP 卖家偶称 SSP 特卡，已在 TEXTURE_GROUPS 单独锁定
                if not (d["textures"] & {"sparkle", "dragon"}):
                    return False, "insert_in_base"

    # Select 层级锁
    if d["select_level"]:
        for other_lv, toks in SELECT_LEVELS.items():
            if other_lv != d["select_level"] and any(k in low_t for k in toks):
                return False, "select_level_mismatch"

    # ---- 3) 表面纹理工艺互斥锁（True Blue 绝不混入 波纹/熔岩/球皮/变形虫/几何/碎冰！）----
    title_tex = detect_textures(t, card)
    ys_low = _fold(_g(card, "year_set") or "").lower()
    is_sapphire_set = ("sapphire" in ys_low) or ("蓝宝石" in str(_g(card, "year_set") or ""))
    if is_sapphire_set:
        # Topps Chrome Sapphire 全系天生就是蓝宝石碎冰底纹，国内卖家常称「金碎冰折 / 蓝碎冰折」，不视为异种纹理冲突
        title_tex = title_tex - {"cracked_ice"}
    if d["textures"]:
        # 本卡带特定纹理（如 geometric / wave / sparkle / mini_diamond / cracked_ice）
        conflict_tex = title_tex - d["textures"]
        if conflict_tex:
            return False, "texture_conflict"
        # 例外：1) Topps Chrome Tennis 的签字卡与 2026 带编平行（如 /150 蓝几何、/250 粉几何）全系自带单一几何底纹，
        #          同色同分母在 Checklist 中无第二张平行卡，卖家常省略「几何」只写「蓝折 /150」；
        #       2) Topps Flagship 纸卡带编 Foilboard（如 /250 紫箔、/99 绿箔）卖家常写「紫折 /250」「绿折 /99」
        tennis_geo_unique = (
            d["textures"] == {"geometric"}
            and "tennis" in ys_low
            and not title_tex
            and (d["is_auto"] or d["denom"] is not None)
        )
        ucl_minidiamond_numbered = (
            d["textures"] == {"mini_diamond"}
            and d["denom"] in (125, 175, 225, 275)
            and "chrome" in ys_low
            and not title_tex
        )
        flagship_foil_numbered = (
            d["textures"] == {"foil"}
            and "chrome" not in ys_low
            and d["denom"] is not None
            and not title_tex
        )
        if not (d["textures"] & title_tex) and not tennis_geo_unique and not ucl_minidiamond_numbered and not flagship_foil_numbered and not code_hit:
            return False, "missing_texture"
    else:
        # 本卡是**纯正镜面无花纹折**（如 True Blue Refractor / Blue Refractor / Silver Prizm / Base）：
        # 标题一旦出现任何花纹词（波纹/熔岩/球皮/变形虫/几何/碎冰/脉冲/小钻/激光/纸折...），100% 淘汰！
        if title_tex:
            return False, "unexpected_texture"

    # ---- 4) 颜色平行锁 ----
    title_cols = detect_colors(t, card, include_silver=True)
    if d["colors"]:
        # 本卡有明确颜色（如 blue / gold / silver）
        if d["colors"] == {"silver"}:
            # Topps Chrome 无编基础银折，国内卖家常写「银折 / Silver / 折射（且无其他颜色与纹理）」
            has_generic_ref = bool(re.search(r"\brefractor\b|折射", low_t)) and not title_tex
            if "silver" not in title_cols and not has_generic_ref:
                return False, "missing_silver"
            other_cols = title_cols - {"silver"}
            if other_cols:
                return False, "color_conflict"
        else:
            allowed_cols = set(d["colors"]) | {"silver"}
            ct_par_low = ("%s %s" % (_g(card, "card_type") or "", _g(card, "parallel") or "")).lower()
            if "aqua/green" in ct_par_low or "aqua green" in ct_par_low:
                allowed_cols.update(("aqua", "green", "blue"))
            if "purple/green" in ct_par_low or "purple green" in ct_par_low:
                allowed_cols.update(("purple", "green"))
            if "red/blue" in ct_par_low or "blue/black" in ct_par_low or "black/white" in ct_par_low:
                allowed_cols.update(("red", "blue", "black", "white"))
            # 2026 Topps Chrome Tennis 的 /250 平行官方虽为 Pink/Purple 粉紫渐变色，国内卖家一半叫粉折一半叫紫折（且 /250 仅此唯一一档！）
            if "tennis" in ys_low and d["denom"] == 250 and (d["colors"] & {"pink", "purple"}):
                allowed_cols.update(("pink", "purple"))
            # 2026 Topps Chrome Tennis 的 /50 金折边框偏暖金，部分卖家（如灰灰代拍）末尾顺手带一个「橘」字但分母明确是 /50（橙折必为 /25）
            if "tennis" in ys_low and d["denom"] == 50 and "gold" in d["colors"]:
                allowed_cols.add("orange")
            # 带编单色平行若卖家同时写装饰词「彩虹折射」但已明确写出主色+分母，彩虹箔在 TEXTURE_GROUPS 里不触发异色
            effective_req_cols = set(d["colors"])
            if "tennis" in ys_low and d["denom"] == 250 and (d["colors"] & {"pink", "purple"}):
                effective_req_cols = {"pink", "purple"}
            if not (effective_req_cols & title_cols):
                # 特例：Topps Chrome Tennis 带编单档平行（如 /150 蓝几何、/199 水蓝、/250 粉几何、/299 水绿），个别卖家只写「190/199编」漏写颜色字
                tennis_numbered_unique_col = ("tennis" in ys_low and d["denom"] in (150, 199, 250, 299, 99, 50) and not (title_cols - {"silver"}))
                if not tennis_numbered_unique_col:
                    if "tricolor" not in d["textures"] and not any(x in ct_par_low for x in ("red/blue", "blue/black", "black/white")):
                        return False, "missing_color"
                    elif any(x in ct_par_low for x in ("red/blue", "blue/black", "black/white")) and not (title_cols & {"red", "blue", "black", "white"}):
                        return False, "missing_color"
            conflict_cols = title_cols - allowed_cols
            if conflict_cols and "tricolor" not in d["textures"]:
                return False, "color_conflict"
    else:
        # 本卡无平行颜色（如无色 Base / 无色特卡 / 无编普签）：严禁混入有色折射！
        non_silver_cols = title_cols - {"silver"}
        cp_low_all = ("%s %s" % (_g(card, "card_type") or "", _g(card, "parallel") or "")).lower()
        if "white" in cp_low_all:
            non_silver_cols = non_silver_cols - {"white"}
        if any(x in cp_low_all for x in ("red/blue", "blue/black", "black/white")):
            non_silver_cols = non_silver_cols - {"red", "blue", "black", "white"}
        # 奇卡无限系列 /10 双联书卡（Booklet）单一平行本身即金闪设计，卖家常写「金平行/金闪版/金折 小书 /10」
        if "booklet" in d["subsets"] and d["denom"] == 10:
            non_silver_cols = non_silver_cols - {"gold"}
        if non_silver_cols and "tricolor" not in d["textures"] and "dragon" not in d["textures"]:
            return False, "unexpected_color"
        if not d["is_insert"] and not d["is_auto"] and not d["is_tcg"] and d["denom"] is None and not d["textures"]:
            # 纯正 Base 基卡（如文班 #136 Base PSA 10）：严禁混入银折 Silver 或任何带「折射 / Refractor」的平行卡！
            if "silver" in title_cols or re.search(r"\brefractor\b|银折|折射", low_t):
                return False, "silver_in_base"

    # ---- 5) 限量分母硬对齐 ----
    if d["is_tcg"]:
        # TCG 宝可梦卡核对集合卡号（如 094/175 或 094）
        if d["pure_num"] and not re.search(rf"(?<!\d)0*{re.escape(d['pure_num'])}(?!\d)", t):
            return False, "wrong_card_number"
    else:
        title_denoms = parse_denoms_in_title(t, allow_year_serial=d["denom"])
        if d["denom"] is not None:
            if d["denom"] not in title_denoms:
                return False, "serial_mismatch"
        else:
            if title_denoms:
                return False, "unexpected_serial"

    return True, "ok"


def relevance(card, title):
    """把样本分为 same（100% 严格同款，参与估值与主展示）/ related（同球员同系列异版，仅折叠备查）/ unrelated。"""
    ok, reason = identity_match(card, title)
    if ok:
        return {"score": 10, "tier": "same", "reason": "ok"}
    d = describe(card)
    score = 0
    if d["subsets"] and (d["subsets"] & detect_subsets(title)):
        score += 4
    if d["textures"] and (d["textures"] & detect_textures(title, card)):
        score += 2
    if d["colors"] and (d["colors"] & detect_colors(title, card)):
        score += 2
    if d["denom"] is not None and d["denom"] in parse_denoms_in_title(title, allow_year_serial=d["denom"]):
        score += 2
    return {"score": score, "tier": ("related" if score >= 3 else "unrelated"), "reason": reason}


# ---------------------------------------------------------------- 3. 卡淘专属靶心召回词生成
_SUBSET_CN_HINT = {
    "moment in time": "时刻",
    "all kings": "All Kings",
    "solus": "Solus",
    "daily dribble": "Daily Dribble",
    "youthquake": "Youthquake",
    "aces": "Aces",
    "center court": "Center Court",
    "grass court": "Grass Court",
    "1980 topps": "45th",
    "stainless stars": "铁板",
    "chromographs": "Chromographs",
    "sky write": "天空签",
    "zodiac": "生肖",
}

_COLOR_CN_SHORT = {
    "blue": "蓝", "gold": "金", "red": "红", "green": "绿", "orange": "橙",
    "purple": "紫", "pink": "粉", "black": "黑", "silver": "银折", "aqua": "水蓝",
    "yellow": "黄", "magenta": "洋红", "white": "白", "platinum": "白金",
}


def cardhobby_queries(card):
    """基于卡面 100% 准确信息，生成专为【卡淘逐词 AND 引擎】定制的 5 路靶心召回词（绝不塞运动废词）。"""
    d = describe(card)
    player = str(_g(card, "player") or "").strip()
    ys = str(_g(card, "year_set") or "").strip()

    # 提取英文姓氏（剥离 'as Professor X' 角色后缀及宝可梦 'ex/gx/vmax/vstar' 后缀）
    p_fold = _fold(player)
    m_en = re.search(r"[（(]([^）)]*[A-Za-z][^）)]*)[）)]", p_fold)
    en_src = m_en.group(1) if m_en else p_fold
    if "/" in en_src:
        en_src = en_src.split("/")[0]
    en_src = re.split(r"\bas\b", en_src, flags=re.I)[0].strip()
    _EN_TAIL_SKIP = {"jr", "sr", "ii", "iii", "iv", "ex", "gx", "vmax", "vstar", "tag"}
    en_ws = [w for w in re.findall(r"[A-Za-z]+", en_src) if len(w) >= 2 and w.lower() not in _EN_TAIL_SKIP]
    if len(en_ws) >= 3 and en_ws[-3].lower() == "van" and en_ws[-2].lower() == "der":
        en_last = " ".join(en_ws[-3:])
    elif len(en_ws) >= 2 and en_ws[-2].lower() in ("de", "van", "von"):
        en_last = " ".join(en_ws[-2:])
    else:
        en_last = en_ws[-1] if en_ws else ""

    # 提取中文名：若是无圆点/连字符分隔的 2~4 字华人/中文名（如 郑钦文、王欣瑜、李梦、夏思凝、陈雨菲、张德培、卡比兽），
    # 国内卡淘卖家 99% 只写中文全名而绝不写拼音姓氏（Zheng/Meng/Yufei），必须标记 is_cn_native 优先用中文全名召回！
    cjk_src = re.sub(r"[（(][^）)]*[）)]", "", player).split("/")[0].strip()
    cjk_clean_only = "".join(re.findall(r"[\u4e00-\u9fff]+", cjk_src))
    has_dot = any(sep in cjk_src for sep in ("·", "•", "・", "-", "－", "—"))
    is_cn_native = bool(cjk_clean_only and not has_dot and 2 <= len(cjk_clean_only) <= 4)
    cjk_parts = [p.strip() for p in re.split(r"[·•・\-－—\s]+", cjk_src) if re.search(r"[\u4e00-\u9fff]", p)]
    cjk_last = cjk_clean_only if is_cn_native else ("".join(re.findall(r"[\u4e00-\u9fff]+", cjk_parts[-1])) if cjk_parts else "")
    # C罗在国内卡淘 95% 标题写「C罗」而非全称「罗纳尔多」（且避免撞大罗）
    if "cristiano ronaldo" in p_fold.lower():
        cjk_last = "C罗"

    # 提取年份与精简产品线（绝不带 Basketball / Tennis / Soccer / Flagship / Series）
    ym = re.search(r"\b(20\d{2})\b", ys)
    year = ym.group(1) if ym else ""
    brand = ""
    for kw, lb in (
        ("Chrome Update", "Chrome Update"), ("Chrome Sapphire", "Sapphire"), ("Bowman University", "Bowman"),
        ("Stadium Club", "Stadium Club"), ("National Treasures", "National Treasures"),
        ("Immaculate", "Immaculate"), ("Impeccable", "Impeccable"), ("Flawless", "Flawless"),
        ("Eminence", "Eminence"), ("Inception", "Inception"), ("Royalty", "Royalty"),
        ("Graphite", "Graphite"), ("Crystal", "Crystal"), ("Merlin", "Merlin"), ("Finest", "Finest"),
        ("Chrome", "Chrome"), ("Optic", "Optic"), ("Prizm", "Prizm"), ("Select", "Select"),
        ("Mosaic", "Mosaic"), ("Crown Royale", "Crown Royale"), ("Noir", "Noir"),
        ("Museum", "Museum"), ("Futera", "Futera"), ("Topps Now", "Topps Now"),
        ("Pokemon", "宝可梦"), ("中国体育", "中国体育"), ("奇卡", "奇卡"), ("Topps", "Topps"),
    ):
        if kw.lower() in ys.lower():
            brand = lb
            break

    # Center Court 在国内卖家标题中极少出现英文原文，不作为卡淘 AND 搜索词（以免 0 条返回）
    sub_en = d["insert"] if (d["insert"] and d["insert"] not in ("stars_insert", "center court")) else ""
    sub_cn = _SUBSET_CN_HINT.get(d["insert"], "") if d["insert"] != "center court" else ""
    den_str = str(d["denom"]) if d["denom"] and d["denom"] > 1 else ("1/1" if d["denom"] == 1 else "")
    col_cn = _COLOR_CN_SHORT.get(d["color"], "")
    slab_word = d["grader"] if (d["grader"] and d["grade_score"] > 0) else ""
    slab_full = ("%s%g" % (d["grader"], d["grade_score"])) if slab_word else ""

    out = []

    # L0：宝可梦 / TCG 专属召回词（如 '卡比兽 094 PSA' / 'Snorlax 094 PSA'）
    if d["is_tcg"]:
        cn_pad = d["card_number"].split("/")[0] if d["card_number"] else ""
        if cjk_last and cn_pad:
            out.append(f"{cjk_last} {cn_pad}" + (f" {slab_word}" if slab_word else ""))
        if en_last and cn_pad:
            out.append(f"{en_last} {cn_pad}" + (f" {slab_word}" if slab_word else ""))
        if cjk_last and slab_word:
            out.append(f"{cjk_last} {slab_full}")

    # L0.5：已评级硬通货专属词（如文班 #136 Base PSA 10 → 精准避开银折/碎冰霸屏，直击 Base PSA10！）
    if slab_word and not d["is_tcg"]:
        is_plain_base_slab = (not d["is_insert"] and not d["is_auto"] and not d["colors"] and not d["textures"] and not den_str)
        if is_plain_base_slab:
            if brand and cjk_last:
                out.append(f"{brand} {cjk_last} Base {slab_word}")
            if year and brand and en_last:
                out.append(f"{year} {brand} {en_last} Base {slab_word}")
            if brand and cjk_last and d["card_number"]:
                out.append(f"{brand} {cjk_last} {d['card_number']} {slab_word}")
            if brand and en_last:
                out.append(f"{brand} {en_last} {slab_full}")
        else:
            if sub_en and en_last:
                out.append(f"{en_last} {sub_en}")
            if sub_cn and cjk_last:
                out.append(f"{cjk_last} {sub_cn}" + (f" {slab_word}" if slab_word else ""))
            if brand and cjk_last:
                out.append(f"{brand} {cjk_last} {slab_word}" + (f" {den_str}" if den_str else ""))
            if brand and en_last:
                out.append(f"{brand} {en_last} {slab_word}" + (f" {den_str}" if den_str else ""))

    # L1：华人运动员优先用中文全名组词（郑钦文/王欣瑜/李梦/夏思凝/陈雨菲/张德培）
    if is_cn_native and cjk_last and not d["is_tcg"]:
        if brand == "Sapphire":
            out.append(f"{year} {cjk_last} 蓝宝石" + (f" {den_str}" if den_str else ""))
            out.append(f"{cjk_last} Sapphire" + (f" {den_str}" if den_str else ""))
            if den_str:
                out.append(f"{cjk_last} 碎冰折 {den_str}")
            else:
                out.append(f"{year} {cjk_last} 碎冰折".strip())
        if sub_cn:
            out.append(f"{cjk_last} {sub_cn}" + (f" {den_str}" if den_str else ""))
        if "porcelain" in d["textures"]:
            out.append(f"{cjk_last} 青花瓷")
        if "booklet" in str(_g(card, "parallel") or "").lower() or "书卡" in str(_g(card, "card_type") or ""):
            out.append(f"{cjk_last} 小书")
            out.append(f"{cjk_last} Booklet")
            if den_str:
                out.append(f"{cjk_last} 无限 {den_str}编" if "无限" in ys else f"{cjk_last} {den_str}编")
        if d["is_auto"]:
            if den_str:
                out.append(f"{cjk_last} {den_str}编")
            if brand and brand not in ("中国体育", "奇卡"):
                out.append(f"{brand} {cjk_last} 签字")
            out.append(f"{year} {cjk_last} 签字".strip())
        elif den_str:
            out.append(f"{year} {cjk_last} {den_str}".strip())

    # L2：国际球员姓氏 + 特卡名
    if en_last and sub_en and not is_cn_native:
        out.append(f"{en_last} {sub_en}")
    if cjk_last and sub_en and sub_en.isascii():
        out.append(f"{cjk_last} {sub_en}")
    if d["insert"] == "all kings" and cjk_last:
        out.append(f"{cjk_last} 扑克")
    if d["insert"] == "1981-82 topps" and d["is_auto"]:
        if en_last:
            out.append(f"{en_last} 复古 签字")
        if cjk_last:
            out.append(f"{cjk_last} 复古 签字")
    if cjk_last and sub_cn and sub_cn != sub_en:
        out.append(f"{cjk_last} {sub_cn}" + (f" {den_str}" if den_str else ""))

    # L2.5：稀缺纹理词（如 Mbappe Sparkle / Wembanyama Dragon / Ronaldo Mini Diamond / 莱巴金娜 蓝 几何）
    _TEX_QUERY_HINT = {
        "sparkle": "Sparkle", "dragon": "龙鳞", "mini_diamond": "Mini Diamond",
        "cracked_ice": "碎冰", "wave": "波纹", "lava": "熔岩", "tricolor": "三色",
        "porcelain": "青花瓷", "geometric": "几何", "mojo": "Mojo",
    }
    for tx in sorted(d["textures"]):
        if tx in _TEX_QUERY_HINT:
            th = _TEX_QUERY_HINT[tx]
            if tx == "geometric" and col_cn and cjk_last and not den_str:
                out.append(f"{cjk_last} {col_cn} 几何")
                if en_last and not is_cn_native:
                    out.append(f"{en_last} Blue" if d["color"] == "blue" else f"{en_last} Geometric")
            elif th.isascii() and en_last and not is_cn_native:
                out.append(f"{en_last} {th}")
            elif cjk_last:
                out.append(f"{cjk_last} {th}")

    # L3：产品线 + 姓氏 + 分母 / 年份 + 姓氏 + 分母（兼容卖家把 Topps Chrome 简写成 TC 或拼错成 Chorme）
    if not is_cn_native:
        if brand == "Sapphire" and cjk_last:
            out.append(f"{cjk_last} 蓝宝石" + (f" {den_str}" if den_str else ""))
            out.append(f"{cjk_last} 碎冰折" + (f" {den_str}" if den_str else ""))
        if cjk_last and col_cn and den_str:
            out.append(f"{cjk_last} {col_cn} {den_str}")
        if brand and en_last and den_str:
            out.append(f"{brand} {en_last} {den_str}")
        if year and en_last and den_str:
            out.append(f"{year} {en_last} {den_str}")
    if brand and cjk_last and den_str:
        out.append(f"{brand} {cjk_last} {den_str}")
    if en_last and d["card_number"] and len(d["card_number"]) <= 8 and not is_cn_native and not d["is_tcg"]:
        out.append(f"{en_last} {d['card_number']}")

    # L4：产品线 + 姓氏 + 签字/颜色（无编卡与签字卡主力召回词）
    if d["is_auto"]:
        if brand and en_last and not is_cn_native:
            out.append(f"{brand} {en_last}" + (" 签字" if cjk_last else " Auto"))
        if cjk_last:
            out.append(f"{year} {cjk_last} 签字".strip())
    elif not d["is_tcg"]:
        if brand and en_last and col_cn and not is_cn_native:
            out.append(f"{brand} {en_last} {col_cn}")
        if year and cjk_last:
            out.append(f"{year} {cjk_last}" + (f" {col_cn}" if col_cn and not den_str else ""))
        elif brand and en_last:
            out.append(f"{brand} {en_last}")

    seen, dedup = set(), []
    for q in out:
        q = " ".join(q.split())
        if q and q.lower() not in seen:
            seen.add(q.lower())
            dedup.append(q)
    return dedup[:5]


def suggest_query(card):
    """返回最适合用户在卡淘搜索框一键粘贴搜索的首选精炼词。"""
    qs = cardhobby_queries(card)
    return qs[0] if qs else str(_g(card, "player") or "").strip()


def query_ladder(card):
    return cardhobby_queries(card)
