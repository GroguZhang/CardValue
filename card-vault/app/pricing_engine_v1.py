# -*- coding: utf-8 -*-
"""pricing_engine_v1.py —— Card Vault 智能定价引擎 v1（挂在外挂层，不改 main.py）。

四个模块全在这里：
  1) 严格锚点过滤 + 硬边界 + IQR + **Exact SKU Bucket 内 90 天加权中位数**
  2) market_multiplier_matrix 学习 + 跨卡横向推演（无成交时的降级路径）
  3) 人工纠偏：/api/cards/{id}/verify、反馈日志、canonical 反写、噪音黑名单聚合
  4) case_hit / SSP 词表驱动，禁止与普通 Insert 混算

核心铁律（用户拍板）：
  · 计算中位数前**必须**按 (Year_Set + Player + Card_Number + Parallel +
    Serial_Denominator + Grade_Status) 六维严格分桶，严禁跨桶混算；
  · 同桶样本 < 3 → **绝不跨桶硬凑**，降级矩阵推演或保留人工锚点；
  · is_verified=1 且 price_lock_floor>0 时，低于保护下限的估值不覆盖。
"""
import json
import logging
import os
import re
import sqlite3
import sys
import time
import unicodedata

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import identity_match as _im
except Exception:
    _im = None

logger = logging.getLogger("pricing_engine_v1")

# ---------------------------------------------------------------- 常量
SERIAL_BUCKETS = ((1, 1, "1_1"), (2, 10, "1_10"), (11, 25, "15_25"), (26, 50, "35_50"),
                  (51, 99, "75_99"), (100, 199, "125_199"), (200, 399, "250_399"))

# 无矩阵数据时的兜底阶梯（相对 base 的倍数，经验值，会被学习结果覆盖）
DEFAULT_LADDER = {"1_1": 14.0, "1_10": 8.0, "15_25": 5.0, "35_50": 3.2,
                  "75_99": 1.9, "125_199": 1.3, "250_399": 1.0, "base": 0.45}

W_30, W_90, W_OLD = 1.0, 0.6, 0.3
MIN_BUCKET_N = 3          # 同桶样本 >=3 才算「高置信度·同款实盘」
EXTREME_MEDIAN_RATIO = 8.0  # 偏离同桶样本自身中位数超 8 倍视为错标/整包漏网毛刺
LOW_CONF_SWING = 0.40     # 样本<2 且波动 >±40% → 不覆盖

# 具体颜色与特殊工艺平行族（长词/高区分度优先，严禁用单单词 refractor 冒充具体颜色）
SPECIFIC_PARALLEL_TOKENS = (
    ("superfractor", ("superfractor", "超级折", "超折", "大真金")),
    ("blue_porcelain", ("blue_porcelain", "青花瓷", "porcelain")),
    ("white_sparkle", ("white sparkle", "white_sparkle", "白闪", "白星光")),
    ("cracked_ice", ("cracked ice", "cracked_ice", "碎冰", "冰折")),
    ("xfractor", ("x-fractor", "xfractor", "x折", "方格折", "棋盘折")),
    ("mojo", ("mojo", "变形虫折", "变形虫", "回纹折", "回纹")),
    ("zebra", ("zebra", "斑马折", "斑马纹")),
    ("logo_par", ("logo prizm", "logo refractor", "logo折", "队标折", "队徽折")),
    ("speckle", ("speckle", "碎点折", "点点折")),
    ("pandora", ("pandora", "潘多拉折", "潘多拉")),
    ("sapphire", ("sapphire", "蓝宝石折", "蓝宝石", "宝蓝折", "蓝碎冰折")),
    ("platinum", ("platinum", "白金折", "白金")),
    ("masterpiece", ("masterpiece", "杰作")),
    ("sketch", ("sketch", "手绘")),
    ("booklet", ("booklet", "小书", "书卡", "双联书")),
    ("metal", ("metal", "金属")),
    ("negative", ("negative", "负片", "底片")),
    ("sepia", ("sepia", "复古折", "棕折")),
    ("black", ("black", "黑折", "黑金", "黑波", "黑几何", "黑冰")),
    ("red", ("red", "红折", "红波", "红冰", "红几何")),
    ("orange", ("orange", "橙折", "橙波", "橙冰", "橙几何")),
    ("gold", ("gold", "金折", "真金", "金波", "金几何", "金冰")),
    ("green", ("green", "绿折", "绿波", "绿冰", "绿几何")),
    ("aqua", ("aqua", "水蓝折", "水蓝", "水波蓝", "湖水蓝", "浅蓝折", "浅蓝", "蓝绿折", "水绿折")),
    ("teal", ("teal", "青折", "湖蓝")),
    ("blue", ("true blue", "blue", "正蓝折", "真蓝折", "蓝折", "蓝波", "蓝冰", "蓝几何", "正蓝", "真蓝")),
    ("purple", ("purple", "紫折", "紫波", "紫冰", "紫几何")),
    ("pink", ("pink", "粉折", "粉冰", "粉波", "粉几何")),
    ("yellow", ("yellow", "黄折", "黄几何")),
    ("magenta", ("magenta", "品红", "洋红")),
    ("tricolor", ("tricolor", "tri-color", "france flag", "red white blue", "red white orange", "三色", "法国旗", "红白蓝", "红白橙")),
    ("dragon", ("dragon scale", "choice dragon", "dragon", "龙鳞", "龙纹")),
    ("white", ("white prizm", "white refractor", "white wave", "white", "白折", "白波纹折", "白版")),
    ("bronze", ("bronze", "brown", "铜折", "古铜", "棕平行", "棕折")),
    ("rr", ("rated rookie", "rr")),
)

# 独立颜色词（排除非版别常用词后，用于标题颜色补充识别与异色冲突拦截）
_SOLO_CJK_COLOR = {
    "black": "黑", "red": "红", "orange": "橙", "gold": "金",
    "green": "绿", "blue": "蓝", "purple": "紫", "pink": "粉", "yellow": "黄", "white": "白",
}
_CJK_COLOR_NOISE = (
    "掘金", "金州", "紫金", "绿军", "绿衫", "红魔", "红军", "蓝军", "蓝月亮", "拜仁慕尼黑", "慕尼黑", "明白",
    "黑曼巴", "黑马", "定金", "押金", "佣金", "金额", "金牌", "金球", "金靴",
    "黄金", "黄蜂", "金童", "红牛", "红土", "蓝天", "绿茵", "粉墨", "粉丝", "彩虹折射", "彩虹折",
)

# 无具体颜色的基础折射词（注意：不能放裸词 'prizm'，否则 Panini Prizm 系列的 Base 普卡标题会被系列名自身误判为折射！）
GENERIC_REFRACTOR_TOKENS = (
    "refractor", "silver prizm", "silver", "银折", "折射", "银",
    "波纹", "波浪", "wave", "geometric", "几何", "pulsar", "脉冲",
    "shimmer", "闪折", "raywave", "光波",
)

PARALLEL_TITLE_TOKENS = {k: v for k, v in SPECIFIC_PARALLEL_TOKENS}
PARALLEL_TITLE_TOKENS["silver_refractor"] = GENERIC_REFRACTOR_TOKENS
PARALLEL_TITLE_TOKENS["refractor"] = GENERIC_REFRACTOR_TOKENS
PARALLEL_TITLE_TOKENS["silver"] = GENERIC_REFRACTOR_TOKENS
PARALLEL_TITLE_TOKENS["prizm"] = GENERIC_REFRACTOR_TOKENS

# 球员常见中英别名补充（兜底纯中文简称或纯英文标题互认）
_PLAYER_SYNONYMS = {
    "curry": ("库里", "stephen curry", "steph curry"),
    "wembanyama": ("文班亚马", "文班", "斑马", "wemby"),
    "doncic": ("东契奇", "卢卡"),
    "lebron": ("詹姆斯", "老詹", "lebron james"),
    "giannis": ("字母哥", "扬尼斯", "antetokounmpo"),
    "jokic": ("约基奇", "约老师"),
    "edwards": ("爱德华兹", "华子", "anthony edwards"),
    "flagg": ("弗拉格", "cooper flagg"),
    "shai": ("亚历山大", "sga", "gilgeous"),
    "jabbar": ("贾巴尔", "天勾", "天钩", "kareem", "abdul-jabbar"),
    "mikel brown": ("小麦克", "小迈克", "小米克尔", "迈克尔布朗", "米克尔 布朗", "mikel brown"),
    "dembele": ("登贝莱", "dembel", "ousmane dembel"),
    "ronaldo": ("c罗", "罗纳尔多", "cristiano"),
    "messi": ("梅西", "lionel messi"),
    "yamal": ("亚马尔", "lamine yamal"),
    "haaland": ("哈兰德",),
    "bellingham": ("贝林厄姆", "贝林"),
    "mbappe": ("姆巴佩",),
    "alcaraz": ("阿尔卡拉斯", "阿卡"),
    "sinner": ("辛纳",),
    "zheng": ("郑钦文", "qinwen"),
    "lulu sun": ("孙璐璐", "孙露露", "lulu sun"),
}

_SEALED_OR_MULTI_RE = re.compile(
    r"(?:fat\s*pack|hanger|blaster|booster|mega\s*(?:box|pack)|hobby\s*(?:box|pack)"
    r"|retail\s*(?:box|pack)|\bsealed\b|unopened|\blot\b|team\s*set|facsimile"
    r"|整盒|整箱|整包|未拆|未开封|拆卡|拆盒|原箱|拆卖|组队|拼包|拼盒|选队|选人|随队|随机"
    r"|盲盒|福袋|一图|打包|整套|全套|合集|捆绑|双人|三人|双签|三签|多人|印刷签|印签"
    r"|(?:[2-9]|\d{2,})\s*张|[二三四五六七八九十百]+\s*张|[\u4e00-\u9fff]{2,}\s+[\u4e00-\u9fff]{2,}等)",
    re.I,
)
_SHIPPING_SAFE_WORDS = (
    "包邮", "包顺丰", "包退", "包换", "包赔", "带原盒", "含原盒", "原包装",
    "贴纸签", "原封卡砖", "原封砖", "带卡砖", "含卡砖", "送卡砖", "配卡砖",
    "球衣物料", "球衣切割", "球衣卡", "球衣号", "穿球衣", "独行侠球衣", "湖人球衣", "勇士球衣",
    "评级壳", "小卡册寄售", "小卡册", "无卡夹", "无卡砖", "无卡膜",
    "带保护壳", "送保护壳", "含保护壳", "配保护壳", "顺丰到付", "改运费", "合并运费",
)
_AUTO_RE = re.compile(r"(?:签字|卡签|亲签|直签|贴纸签|墨迹|签名|\bautos?\b|autographs?|\bsigned\b)", re.I)
_NON_AUTO_RE = re.compile(r"(?:无签字|非签字|不带签|non[\s\-]*auto)", re.I)
_SLAB_RE = re.compile(
    r"(?<![A-Za-z])(PSA|BGS|SGC|CGC|ACE|CCG|CSG|TAG|PCG|BGN|GBTC|BCTC|PACG|ASGC|CCIC|公博)\s*(?:评级)?\s*[:：#\-分]?\s*(10|[1-9](?:\.[05])?)(?![0-9.])",
    re.I,
)
_REDEMPTION_SALE_RE = re.compile(
    r"(?:交换板|交换版|兑换板|兑换卡|刮刮卡|只发板|不发码|\bredemption\b)",
    re.I,
)

_NORM_RE = re.compile(r"[\s\-_·•・.,，、/|()（）\[\]【】]+")


def _fold_ascii(text):
    s = unicodedata.normalize("NFKD", str(text or ""))
    return "".join(ch for ch in s if not unicodedata.combining(ch))


def _norm(text):
    return _NORM_RE.sub("", _fold_ascii(text)).lower()


def _token_in_text(token, low_text):
    """短英文词走词边界匹配，避免 'rr' 撞 'curry'、'red' 撞 'incredible'。"""
    tok = str(token or "").strip().lower()
    if not tok:
        return False
    if tok.isascii() and re.match(r"^[a-z0-9]+$", tok):
        if len(tok) <= 5:
            return bool(re.search(r"\b%s\b" % re.escape(tok), low_text))
    return tok in low_text


def _strip_context_noise(title, card):
    """剥离球员姓名、系列固有词与常见非颜色双字词，防止名字/队名误触发平行色。"""
    t = _fold_ascii(str(title or "")).lower()
    for w in _SHIPPING_SAFE_WORDS + _CJK_COLOR_NOISE + ("大真金白银", "小真金白银", "大真金", "小真金"):
        t = t.replace(w, " ")
    player_raw = _fold_ascii(str(_get(card, "player") or "")).lower()
    for part in re.findall(r"[a-z]{3,}|[\u4e00-\u9fff]{2,}", player_raw):
        t = t.replace(part, " ")
    ys_raw = _fold_ascii(str(_get(card, "year_set") or "")).lower()
    if "sapphire" in ys_raw or "蓝宝石" in ys_raw:
        t = t.replace("sapphire", " ").replace("蓝宝石", " ")
    return t


def _get(row, key, default=""):
    if row is None:
        return default
    try:
        keys = row.keys()
    except AttributeError:
        return row.get(key, default) if isinstance(row, dict) else default
    return row[key] if key in keys else default


# ---------------------------------------------------------------- 桶
def _denom_of(card):
    """编数分母（1/1 → 1；/250 → 250；无编 → None；四位年份与宝可梦集合号排除）。"""
    if _im is not None:
        return _im.denom_of(card)
    s = str(_get(card, "serial") or "")
    if re.search(r"one\s*of\s*one|1\s*of\s*1|\b1\s*/\s*1\b", s, re.I):
        return 1
    for pat in (r"(\d{1,4})\s*/\s*(\d{1,4})", r"/\s*(\d{1,4})", r"(\d{1,4})\s*编"):
        m = re.search(pat, s)
        if m:
            try:
                den = int(m.group(2) if m.lastindex == 2 else m.group(1))
                if 1900 <= den <= 2099:
                    continue
                if den >= 1:
                    return den
            except ValueError:
                continue
    return None


def _extract_title_denoms(title, card=None):
    """提取标题中出现的所有有效限量分母（排除 1900-2099 年份与宝可梦集合号）。"""
    if card is not None and _im is not None:
        d = _im.describe(card)
        if d.get("is_tcg"):
            return set()
        return _im.parse_denoms_in_title(title, allow_year_serial=d.get("denom"))
    t = str(title or "")
    out = set()
    if re.search(r"one\s*of\s*one|1\s*of\s*1|\b1\s*/\s*1\b|\b1\s*编\b", t, re.I):
        out.add(1)
    for m in re.finditer(r"(?<!\d)(?:\d{1,4}\s*)?/\s*(\d{1,4})\b", t):
        den = int(m.group(1))
        if not (1900 <= den <= 2099) and 1 <= den <= 3999:
            out.add(den)
    for m in re.finditer(r"(?<!\d)(?:\d{1,4}\s*)?of\s*(\d{1,4})\b", t, re.I):
        den = int(m.group(1))
        if not (1900 <= den <= 2099) and 1 <= den <= 3999:
            out.add(den)
    for m in re.finditer(r"(?<!\d)(\d{1,4})\s*编", t):
        den = int(m.group(1))
        if not (1900 <= den <= 2099) and 1 <= den <= 3999:
            out.add(den)
    return out


def _denom_bucket(den):
    if den is None:
        return "base"
    for lo, hi, label in SERIAL_BUCKETS:
        if lo <= den <= hi:
            return label
    return "over_399"


def _grade_bucket(card):
    grader = str(_get(card, "grader") or "").strip().upper()
    if grader in ("RAW", "裸卡", "NONE"):
        grader = ""
    try:
        score = float(_get(card, "grade_score") or 0)
    except (TypeError, ValueError):
        score = 0.0
    if not grader or score <= 0:
        m = _SLAB_RE.search("%s %s" % (_get(card, "card_type") or "", _get(card, "parallel") or ""))
        if m:
            grader = grader or m.group(1).upper()
            if score <= 0:
                try:
                    score = float(m.group(2))
                except ValueError:
                    score = 0.0
    if not grader and score <= 0:
        return "raw"
    return "%s%s" % (grader or "GRADED", ("%g" % score) if score else "")


def _sale_grade_bucket(title):
    m = _SLAB_RE.search(str(title or ""))
    if not m:
        return "raw"
    grader = m.group(1).upper()
    try:
        score = float(m.group(2))
    except ValueError:
        score = 0.0
    return "%s%s" % (grader, ("%g" % score) if score else "")


def _parallel_family(parallel):
    """把自由文本平行名归一到标准平行族（如 'True Blue Refractor' → 'blue'）。"""
    p = _fold_ascii(str(parallel or "")).strip().lower()
    # 「Base Case Hit / Base Autograph / Base /49 / Base SSP / Base Case Hit (Club King)」及「Tiger Zodiac Emblem /12」
    # 或误把签字子系列本名（如 'Sky Write Signatures' / 'Chromographs' / 'Peerless Signatures'）填进 parallel 列时，本质都是无额外颜色平行的本体 base！
    if p.startswith("base"):
        rest = re.sub(r"\([^)]*\)|（[^）]*）|/\s*\d+|\b\d+\s*编?\b", " ", p[4:])
        rest = re.sub(
            r"\b(case|hit|autographs?|auto|on|card|sp|ssp|rc|rookie|insert|numbered|serialized|"
            r"diamonds?|rubies|ruby|emeralds?|club|spade|heart|king|queen|jack|ace)\b|签字|卡签|直签",
            " ", rest)
        if not rest.strip(" -_()（）"):
            return "base"
    if "zodiac" in p and "emblem" in p:
        return "base"
    if _im is not None:
        sub_hits = _im.detect_subsets(p)
        if sub_hits:
            # 只要没有夹带明确颜色或特殊折射纹理，纯子系列名填在 parallel 一律归一为 base
            if not _im.detect_colors(p, include_silver=False) and not _im.detect_textures(p):
                return "base"
    if re.match(r"^(?:numbered\s*)?/\s*\d+\s*编?$", p):
        return "serialized"
    if p in ("", "base", "普卡", "基础", "基础卡", "none"):
        return "base"
    if p == "serialized":
        return "serialized"
    if p == "prizm":
        return "silver_refractor"
    # 颜色优先于纹理作为主平行族（如 'Orange Mojo Refractor' -> 'orange'；三色 Tricolor 本身即复合色，优先归 tricolor）
    if any(_token_in_text(tok, p) for tok in PARALLEL_TITLE_TOKENS.get("tricolor", ())):
        return "tricolor"
    _COLOR_FAMS = ("black", "red", "orange", "gold", "green", "aqua", "teal", "blue", "purple", "pink", "yellow", "magenta", "white", "bronze", "platinum")
    for cf in _COLOR_FAMS:
        toks = PARALLEL_TITLE_TOKENS.get(cf, ())
        if cf == p or any(_token_in_text(tok, p) for tok in toks):
            return cf
    matched_specific = []
    for fam, toks in SPECIFIC_PARALLEL_TOKENS:
        if fam == p or any(_token_in_text(tok, p) for tok in toks):
            matched_specific.append(fam)
    if matched_specific:
        return matched_specific[0]
    for solo_fam, cjk_ch in _SOLO_CJK_COLOR.items():
        if cjk_ch in p:
            return solo_fam
    if any(_token_in_text(tok, p) for tok in GENERIC_REFRACTOR_TOKENS):
        return "silver_refractor"
    return p


def bucket_key(card):
    """六维严格桶键。同桶才允许算中位数。"""
    player = _norm(re.sub(r"[（(][^）)]*[）)]", "", str(_get(card, "player") or "")))
    par_raw = str(_get(card, "parallel") or "").strip()
    if not par_raw:
        # 若 parallel 未单填但 card_type 写了折射颜色（如 'True Blue Refractor /150'），自动提炼平行族
        ct_fam = _parallel_family(_get(card, "card_type"))
        if ct_fam not in ("base", str(_get(card, "card_type") or "").strip().lower()):
            par_raw = ct_fam
    sub_tag = ""
    tex_tag = ""
    if _im is not None:
        desc = _im.describe(card)
        sub_tag = desc.get("insert") or ""
        tex_tag = "+".join(sorted(desc.get("textures") or ()))
    cn_part = str(_get(card, "card_number") or "").strip().lower() or sub_tag
    par_part = _parallel_family(par_raw)
    if tex_tag:
        par_part = "%s+%s" % (par_part, tex_tag)
    return (
        _norm(_get(card, "year_set")),
        player,
        cn_part,
        par_part,
        _denom_bucket(_denom_of(card)),
        _grade_bucket(card),
    )


# ---------------------------------------------------------------- 样本处理
def _sale_age_days(sold_date):
    text = str(sold_date or "").strip()
    if not text:
        return 9999.0
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d", "%Y-%m-%dT%H:%M:%S"):
        try:
            t = time.mktime(time.strptime(text[:len(time.strftime(fmt))], fmt))
            return max(0.0, (time.time() - t) / 86400.0)
        except (ValueError, OverflowError):
            continue
    m = re.search(r"(20\d{2})-(\d{1,2})-(\d{1,2})", text)
    if m:
        try:
            t = time.mktime((int(m.group(1)), int(m.group(2)), int(m.group(3)), 0, 0, 0, 0, 0, -1))
            return max(0.0, (time.time() - t) / 86400.0)
        except (ValueError, OverflowError):
            pass
    return 9999.0


def age_weight(days):
    if days <= 30:
        return W_30
    if days <= 90:
        return W_90
    return W_OLD


def weighted_median(pairs):
    """pairs: [(value, weight)] → 加权中位数。"""
    items = sorted((float(v), float(w)) for v, w in pairs if v and v > 0 and w > 0)
    if not items:
        return 0.0
    total = sum(w for _, w in items)
    half = total / 2.0
    acc = 0.0
    for value, weight in items:
        acc += weight
        if acc >= half:
            return value
    return items[-1][0]


def _percentile_linear(sorted_vals, q):
    """标准线性插值分位数（q ∈ [0, 1]）。"""
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    if n == 1:
        return sorted_vals[0]
    pos = (n - 1) * q
    lo = int(pos)
    hi = min(lo + 1, n - 1)
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def iqr_bounds(prices):
    """自适应两段式去极值边界：
    1) n>=3 时先按样本自身中位数剔除偏离 >8 倍的极端毛刺（不依赖人工旧估值，杜绝错价自锁）；
    2) n>=4 时再用线性插值 Tukey IQR (1.5x) 精确截断离群高低价。
    返回 (lo, hi, kept_values)。
    """
    vals = sorted(float(p) for p in prices if p and float(p) > 0)
    if not vals:
        return 0.0, 0.0, []
    if len(vals) >= 3:
        med = _percentile_linear(vals, 0.5)
        if med > 0:
            band = [v for v in vals if (med / EXTREME_MEDIAN_RATIO) <= v <= (med * EXTREME_MEDIAN_RATIO)]
            if len(band) >= 2:
                vals = band
    if len(vals) < 4:
        return vals[0], vals[-1], vals
    q1 = _percentile_linear(vals, 0.25)
    q3 = _percentile_linear(vals, 0.75)
    iqr = q3 - q1
    if iqr <= 0:
        return vals[0], vals[-1], vals
    lo, hi = max(0.5, q1 - 1.5 * iqr), q3 + 1.5 * iqr
    kept = [v for v in vals if lo <= v <= hi]
    if not kept:
        return vals[0], vals[-1], vals
    return lo, hi, kept


def iqr_filter(prices):
    return iqr_bounds(prices)[2]


def _title_has_number(title, number):
    if not number:
        return False
    t = str(title or "")
    num = str(number).strip().lstrip("#")
    if not num:
        return False
    patterns = [r"#\s*%s\b", r"\bNO\.?\s*%s\b", r"(?<![/\d])%s(?![/\d\w])"]
    for p in patterns:
        try:
            for m in re.finditer(p % re.escape(num), t, re.I):
                # 排除代卖末尾纯货号（如「纯稚666壹」1115捺紋 或 专收必备2「初霁556壹」）里的无关纯数字
                if p.startswith("(?<") and num.isdigit():
                    around = t[max(0, m.start() - 3):min(len(t), m.end() + 3)]
                    if "「" in around or "」" in around:
                        continue
                return True
        except re.error:
            continue
    return False


def _title_has_serial(title, denom):
    if not denom:
        return False
    return int(denom) in _extract_title_denoms(title)


def _title_hit_specific_family(clean_title, fam):
    scan_t = clean_title.replace("品红折", " magenta ").replace("品红", " magenta ").replace("洋红折", " magenta ").replace("洋红", " magenta ")
    toks = PARALLEL_TITLE_TOKENS.get(fam, ())
    if any(_token_in_text(tok, scan_t) for tok in toks):
        return True
    cjk_ch = _SOLO_CJK_COLOR.get(fam)
    if cjk_ch and cjk_ch in scan_t:
        return True
    return False


def _title_has_parallel(title, parallel, card=None):
    """支持复合平行词（如 'True Blue Refractor' / 'Silver Prizm'）与异色互斥判定。"""
    clean = _strip_context_noise(title, card or {})
    if not clean.strip():
        return False
    fam = _parallel_family(parallel)
    if fam in ("base", ""):
        return False
    if fam == "serialized":
        return True
    if fam == "silver_refractor":
        if not any(_token_in_text(tok, clean) for tok in GENERIC_REFRACTOR_TOKENS):
            return False
        # 银折/基础折射不得混入明确的有色折射词
        for other_fam, _ in SPECIFIC_PARALLEL_TOKENS:
            if other_fam in ("sapphire", "rr"):
                continue
            if other_fam == "booklet" and card is not None and any(k in str(_get(card, "card_type") or "").lower() for k in ("booklet", "小书", "书卡")):
                continue
            if _title_hit_specific_family(clean, other_fam):
                return False
        return True
    if fam in PARALLEL_TITLE_TOKENS:
        return _title_hit_specific_family(clean, fam)
    # 未收录自定义版别：剥掉通用修饰词后匹配有效词根
    generic_ignore = {"base", "true", "refractor", "prizm", "parallel", "card"}
    parts = [w for w in re.split(r"[\s\-_/()（）]+", _fold_ascii(str(parallel or "")).lower())
             if len(w) >= 2 and w not in generic_ignore]
    return bool(parts) and any(_token_in_text(w, clean) for w in parts)


def _card_player_match(card, title):
    p_raw = str(_get(card, "player") or "").strip()
    if not p_raw:
        return True
    t_fold = _fold_ascii(str(title or "")).lower()
    t_norm = _norm(title)
    p_fold = _fold_ascii(p_raw).lower()

    # 同姓兄弟/重名硬防呆（与捡漏雷达 CONFLICTING_NAMES_MAP 双端实时同脑免疫）
    if "leonard miller" in p_fold and "brandon" in t_fold:
        return False
    if "brandon miller" in p_fold and "leonard" in t_fold:
        return False
    if "giannis" in p_fold and any(x in t_fold for x in ("thanasis", "萨纳西斯", "字母弟", "字母哥哥哥", "kostas", "科斯塔斯")):
        return False
    if "amen thompson" in p_fold and any(x in t_fold for x in ("ausar", "奥萨尔", "klay", "克莱")):
        return False
    if "cristiano ronaldo" in p_fold and any(x in t_fold for x in ("felicio", "费利西奥", "nazario", "纳扎里奥", "ronaldinho", "罗纳尔迪尼奥", "大罗", "小罗", "lucarelli", "biraghi")):
        return False
    if "jayson tatum" in p_fold and any(x in t_fold for x in ("paxley", "帕克斯利", "channing")):
        return False
    if "vinicius" in p_fold and "souza" not in p_fold and any(x in t_fold for x in ("souza", "索萨", "carlos vinicius")):
        return False
    if "djokovic" in p_fold and "novak" in p_fold and any(x in t_fold for x in ("lazar", "拉扎尔", "djordje")):
        return False
    if "sebastian korda" in p_fold and any(x in t_fold for x in ("petr", "彼得", "nelly", "奈莉", "jessica", "kodat", "科达特", "arokodare", "阿罗科达雷")):
        return False

    aliases = set()
    cn_part = re.sub(r"[（(][^）)]*[）)]", "", p_raw).strip()
    if len(cn_part) >= 2:
        aliases.add(_norm(cn_part))
        for sep in ("·", "•", "・", "-", "－", "—"):
            if sep in cn_part:
                tail = cn_part.split(sep)[-1].strip()
                if len(tail) >= 2:
                    aliases.add(_norm(tail))
    m = re.search(r"[（(]([^）)]+)[）)]", p_raw)
    en_part = m.group(1).strip() if m else (p_raw if re.search(r"[A-Za-z]", p_raw) else "")
    en_surname = ""
    if en_part:
        en_clean = _fold_ascii(en_part).lower().strip()
        # 双人卡（如 Mirra Andreeva / Victoria Mboko，排除角色/演员 Frodo/Elijah 与 Jean Grey）必须同时命中两名球员姓氏，防止单人卡混入双签！
        if "/" in en_clean and "frodo" not in en_clean and "jean grey" not in en_clean:
            dual_parts = [dp.strip() for dp in en_clean.split("/") if dp.strip()]
            cn_dual_parts = [cp.strip() for cp in cn_part.split("/") if cp.strip()] if "/" in cn_part else []
            for idx_dp, dp in enumerate(dual_parts):
                dp_words = [w for w in re.findall(r"[a-z]+", dp) if len(w) >= 3 and w not in ("jr", "sr", "iii")]
                dp_sur = dp_words[-1] if dp_words else ""
                cp_tok = _norm(cn_dual_parts[idx_dp].split("·")[-1]) if idx_dp < len(cn_dual_parts) else ""
                if dp_sur and dp_sur not in t_fold and (not cp_tok or cp_tok not in t_norm):
                    return False
        if "/" in en_clean:
            en_clean = en_clean.split("/")[0].strip()
        en_clean = re.split(r"\bas\b", en_clean, flags=re.I)[0].strip()
        if len(en_clean) >= 3:
            aliases.add(_norm(en_clean))
        words = [w for w in re.findall(r"[a-z]+", en_clean) if len(w) >= 3 and w not in ("jr", "sr", "iii", "vmax", "vstar")]
        if words:
            en_surname = words[-1]
            aliases.add(_norm(en_surname))
    for key, syns in _PLAYER_SYNONYMS.items():
        if key in p_fold or any(s in p_fold for s in syns):
            aliases.add(_norm(key))
            for s in syns:
                aliases.add(_norm(s))
    aliases = {a for a in aliases if len(a) >= 2}
    if not aliases:
        return True
    if not any(a in t_norm for a in aliases):
        return False

    # 防老六卖家蹭热度锁（如欧文 Moment in Time 写「Kyrie Irving ... 背景库里」或约维奇搜出「Iva Jovic ... 贾斯敏 保利尼 签字」）：
    ys_raw = str(_get(card, "year_set") or "")
    is_tcg_card = any(k in ("%s %s" % (_get(card, "sport") or "", ys_raw)).lower() for k in ("宝可", "pokemon", "ptcg"))
    if en_surname and not is_tcg_card and not any(k in ys_raw for k in ("中国体育", "奇卡", "卡游")):
        en_tokens_in_title = re.findall(r"[a-z]{3,}", t_fold)
        # 允许常见少写末尾 1 个重音字母的代卖手误（如 Dembélé -> Dembel）
        surname_stem = en_surname[:-1] if len(en_surname) >= 6 else en_surname
        if len(en_tokens_in_title) >= 4 and en_surname not in t_fold and surname_stem not in t_fold:
            return False
    # 单人卡若标题中同时出现了在库其他非本卡知名球星的中文名（如 Iva Jovic 标题里却写「贾斯敏 保利尼」），拦截串名错标！
    if "/" not in p_raw and "dual" not in str(_get(card, "card_type") or "").lower():
        for other_cn in ("保利尼", "高芙", "萨巴伦卡", "阿尔卡拉斯", "辛纳", "莎拉波娃", "吴艳妮", "孙颖莎", "王楚钦"):
            if other_cn not in cn_part and other_cn in str(title or ""):
                return False
    # 纯中文或中英标题尾部堆砌多人热点词拦截
    if len(cn_part) >= 2 and "·" not in cn_part and not is_tcg_card:
        pos = str(title or "").find(cn_part)
        if pos > 35 and re.search(r"非" + re.escape(cn_part), str(title or "")):
            return False
        head_en = re.findall(r"[A-Z][a-z]{2,}\s+[A-Z][a-z]{2,}", _fold_ascii(str(title or "")[:38]))
        # 排除系列固有词与特卡名（如 Topps Chrome / Panini Prizm / Gold Hunting / Premier Area / China Sports）
        real_other_names = [
            nm for nm in head_en
            if en_surname not in nm.lower() and not any(sw in nm.lower() for sw in (
                "topps", "panini", "chrome", "prizm", "optic", "select", "royalty", "sapphire",
                "immaculate", "impeccable", "eminence", "finest", "bowman", "merlin", "pokemon",
                "start", "deck", "center", "grass", "clay", "grand", "china", "sports",
                "gold", "hunting", "premier", "area", "future", "stars", "moment", "time",
                "daily", "dribble", "all", "kings", "white", "sparkle", "stainless", "national",
                "treasures", "crown", "royale", "stadium", "club", "world", "cup",
            ))
        ]
        if real_other_names and en_surname and en_surname not in _fold_ascii(str(title or "")[:45]).lower():
            return False
    return True


def _card_line_match(card, title):
    ys = _fold_ascii(str(_get(card, "year_set") or "")).lower()
    t = _fold_ascii(str(title or "")).lower()
    if not ys or not t:
        return True
    # 品牌互斥（两边都写了明确发卡商时；Bowman 是 Topps 旗下子品牌，国内卖家常写 'Topps Chrome Bowman'）
    brands = ("topps", "panini", "upper deck", "leaf", "futera", "bowman")
    cb = next((b for b in brands if b in ys), "")
    tb = next((b for b in brands if b in t), "")
    if cb and tb and cb != tb and {cb, tb} != {"topps", "bowman"}:
        return False
    # 蓝宝石 / Chrome Update 产品线硬隔离（特例：Topps Chrome Tennis 普通盒不存在碎冰折 Cracked Ice，
    # 唯独 Topps Chrome Sapphire 才是碎冰底纹！国内代卖商如拔脚代卖常把 2024 Topps Chrome Sapphire 网球漏写蓝宝石直接写成『Topps Chrome/Chorme 网球 碎冰折』）
    c_sap = ("sapphire" in ys) or ("蓝宝石" in str(_get(card, "year_set") or ""))
    t_sap = ("sapphire" in t) or ("蓝宝石" in str(title or ""))
    if not t_sap and c_sap and "topps" in ys and "tennis" in ys and ("碎冰" in str(title or "") or "cracked ice" in t):
        t_sap = True
    if c_sap != t_sap:
        return False
    c_upd = bool(re.search(r"chrome\s*update|\btcu\b", ys))
    t_upd = bool(re.search(r"chrome\s*updates?|(?<![a-z0-9])tcu(?![a-z0-9])|tc\s*update|\bupdate\b.*(?:topps|chrome)|(?:topps|chrome).*\bupdate\b", t))
    if c_upd != t_upd:
        return False

    # 核心子产品线硬隔离（如 Topps Chrome ≠ Topps Flagship ≠ Match Attax ≠ Hoops ≠ Finest ≠ Inception）
    if "match attax" in t or "游戏版" in str(title or "") or "卡游" in str(title or ""):
        if "match attax" not in ys and "卡游" not in str(_get(card, "year_set") or ""):
            return False
    _PRODUCT_LINES = (
        ("stadium club", r"stadium\s*club"),
        ("national treasures", r"national\s*treasures|\bnt\b|国宝"),
        ("crown royale", r"crown\s*royale|皇冠"),
        ("immaculate", r"\bimmaculate\b|\bimm\b|爱咪咪"),
        ("impeccable", r"\bimpeccable\b|小真金"),
        ("eminence", r"\beminence\b|大真金"),
        ("flawless", r"\bflawless\b|手提箱"),
        ("inception", r"\binception\b|盗梦"),
        ("royalty", r"\broyalty\b|王权"),
        ("graphite", r"\bgraphite\b"),
        ("crystal", r"\bcrystal\b"),
        ("merlin", r"\bmerlin\b|梅林"),
        ("museum", r"\bmuseum\b|博物馆"),
        ("finest", r"\bfinest\b"),
        ("pristine", r"\bpristine\b"),
        ("bowman", r"\bbowman\b|鲍曼"),
        ("prizm", r"\bprizm\b|\bpz\b"),
        ("optic", r"\boptic\b|\bop\b|杜蕾斯"),
        ("select", r"\bselect\b"),
        ("mosaic", r"\bmosaic\b|马赛克"),
        ("noir", r"\bnoir\b"),
        ("hoops", r"\bhoops\b"),
        ("signature class", r"signature\s*class"),
        ("topps now", r"topps\s*now"),
        ("chrome", r"\bchrome\b|\bchorme\b|\btc\b|\btcu\b"),
    )
    c_lines = {name for name, pat in _PRODUCT_LINES if re.search(pat, ys)}
    t_lines = {name for name, pat in _PRODUCT_LINES if re.search(pat, str(title or "").lower())}
    # Donruss Optic Choice Dragon 等标题若同时带 Prizm（如 '2024 Optic Choice Dragon Prizm'），不算异线冲突
    if "optic" in c_lines and "optic" in t_lines:
        t_lines.discard("prizm")
    # Chronicles 编年史卡内含多子品牌（如 Chronicles National Treasures），不做反向剔除
    if "chronicles" not in ys:
        if c_lines and t_lines and not (c_lines & t_lines):
            return False
        if "chrome" in c_lines and ("flagship" in t or "旗舰" in str(title or "")) and "chrome" not in t_lines:
            return False
        if not c_lines and t_lines:
            # 本卡是纯 Topps Flagship 旗舰纸卡（如 2025-26 Topps Basketball），严禁混入 Chrome / Finest / Hoops
            return False

    # 跨年赛季精确锁（2022-23 ≠ 2023-24！支持 2025-2026 / 2025‑26 / 23-24 多种破折号写法，严禁首尾年份搭桥串台）
    _DASH_CLS = r"[-/\u2010\u2011\u2012\u2013\u2014\u2212]"
    def _extract_seasons(s):
        seasons = set()
        for m in re.finditer(rf"\b((?:19|20)(\d{{2}}))\s*{_DASH_CLS}\s*(\d{{2,4}})\b", s):
            y1, tail = int(m.group(1)), m.group(3)
            y2 = int(tail) if len(tail) == 4 else int(m.group(1)[:2] + tail)
            if y2 == y1 + 1:
                seasons.add("%d-%02d" % (y1, y2 % 100))
        for m in re.finditer(rf"(?<!\d)(2[0-9])\s*{_DASH_CLS}\s*(2[1-9])(?!\d)", s):
            y1, y2 = 2000 + int(m.group(1)), 2000 + int(m.group(2))
            if y2 == y1 + 1:
                seasons.add("%d-%02d" % (y1, y2 % 100))
        return seasons

    c_seasons = _extract_seasons(ys)
    t_seasons = _extract_seasons(t)
    # 剔除形如 1980-2025 周年纪念跨度
    if c_seasons and t_seasons:
        if not (c_seasons & t_seasons):
            return False
        return True

    c_years = set(re.findall(r"(?:19|20)\d{2}", ys))
    if c_years:
        for m in re.finditer(rf"((?:19|20)\d{{2}})\s*{_DASH_CLS}\s*(\d{{2}})\b", ys):
            c_years.add(m.group(1)[:2] + m.group(2))
        t_years = set(re.findall(r"(?:19|20)\d{2}", t))
        for m in re.finditer(rf"((?:19|20)\d{{2}})\s*{_DASH_CLS}\s*(\d{{2}})\b", t):
            t_years.add(m.group(1)[:2] + m.group(2))
        for sy in t_seasons:
            y_start = int(sy[:4])
            t_years.add(str(y_start))
            t_years.add(str(y_start + 1))
        if t_years and not (c_years & t_years):
            # 特例 1：2026-27 Topps Now 休赛期即时卡发售于 2026 夏秋，卖家常写单年 '2026 Topps Now'；
            # 特例 2：2023-24 欧冠系列发售于 2024 春夏，卖家常简写 '2024 Topps Stadium Club Chrome'；
            # 特例 3：2026 Topps Chrome Tennis 发售于 2025 年底/2026 年初，个别卖家手误写成 '2025 Topps Chrome Tennis'（而 2025 年官方并未发行过 Topps Chrome Tennis！）
            if "2025" in t_years and "2026" in c_years and "topps chrome tennis" in ys:
                return True
            return False
    return True


def _card_wants_auto(card):
    if int(_get(card, "is_auto") or 0) == 1:
        return True
    tk = str(_get(card, "tier_key") or "").strip().lower()
    if tk.startswith("s_") or tk == "base_auto":
        return True
    ct = "%s %s" % (_get(card, "card_type") or "", _get(card, "parallel") or "")
    if _NON_AUTO_RE.search(ct):
        return False
    if _AUTO_RE.search(ct):
        return True
    # 兜底扫备注：如范德萨 Eminence 只在 notes 里写了「原卡直签（On-Card Auto）」，is_auto 漏标
    notes = str(_get(card, "notes") or "")
    return bool(notes and not _NON_AUTO_RE.search(notes) and _AUTO_RE.search(notes))


def _sale_is_auto(title):
    t = str(title or "")
    if _NON_AUTO_RE.search(t):
        return False
    return bool(_AUTO_RE.search(t))


def anchor_check(card, sale, case_tokens, noise_words=()):
    """六维严格同桶校验 + 严格锚点：
    依次校验：噪音/整盒 → 球员 → 年份/产品线 → 签字状态 → 评级壳档位 → 编数分母 → 版别/特卡/卡号锚点。
    返回 (ok, reason)。reason 用于 anchor_reject_log。
    """
    title = str(sale.get("title") or "").strip()
    if not title:
        return False, "empty_title"

    # 0) 剔除 1 元无出价流拍占位与整盒/拼团/黑名单词
    price = float(sale.get("price") or 0)
    bids = sale.get("bid_count")
    if price <= 1.0 and bids is not None and int(bids or 0) == 0:
        return False, "unsold_placeholder"
    stripped_ship = title
    for sw in _SHIPPING_SAFE_WORDS:
        stripped_ship = stripped_ship.replace(sw, " ")
    is_dual_card = ("dual" in str(_get(card, "card_type") or "").lower()) or (
        "/" in str(_get(card, "player") or "")
        and "frodo" not in str(_get(card, "player") or "").lower()
        and "jean grey" not in str(_get(card, "player") or "").lower()
    )
    check_ship = re.sub(r"双人签?|双签", " ", stripped_ship) if is_dual_card else stripped_ship
    if _SEALED_OR_MULTI_RE.search(check_ship):
        return False, "sealed_or_multi"
    # 卡淘多张打包老六标题：没有空格地连写 >=3 个不同球员全名（如「法比安马洛桑 卡斯珀鲁德 克耶高斯 ... 蓝折 150编」）
    if not is_dual_card:
        cjk_runs = re.findall(r"[\u4e00-\u9fff]{4,9}", check_ship)
        if len(cjk_runs) >= 5 and re.search(r"不保卡品|多张|合售|打包", check_ship):
            return False, "sealed_or_multi"
    if any(w and w in stripped_ship for w in NOISE_HINTS) or any(w and w in stripped_ship for w in (noise_words or ())):
        return False, "noise_word"
    # 实物卡（尤其已评级卡）严禁混入『交换板 / 兑换卡 / 只发板不发码』成交（除非本卡自己就是兑换板）！
    if _REDEMPTION_SALE_RE.search(title):
        card_blob = "%s %s %s" % (_get(card, "card_type") or "", _get(card, "parallel") or "", _get(card, "notes") or "")
        if not _REDEMPTION_SALE_RE.search(card_blob):
            return False, "redemption_mismatch"

    # 1) 跨运动类别硬隔离（防止足球 Ruud Gullit 撞进网球 Casper Ruud！）
    sport_raw = str(_get(card, "sport") or "")
    if "网球" in sport_raw and any(k in title for k in ("英超", "欧冠", "西甲", "德甲", "意甲", "世界杯", "切尔西", "曼联", "皇马", "巴萨")):
        if "网球" not in title and "tennis" not in title.lower():
            return False, "wrong_sport"
    if "足球" in sport_raw and any(k in title for k in ("网球", "温网", "法网", "澳网", "美网", "NBA")):
        return False, "wrong_sport"
    if "篮球" in sport_raw and any(k in title for k in ("英超", "欧冠", "网球", "宝可梦")):
        return False, "wrong_sport"

    if "橄榄球" in title or "克利夫兰布朗" in title or "nfl" in title.lower():
        if "橄榄" not in sport_raw and "football" not in str(_get(card, "year_set") or "").lower():
            return False, "wrong_sport"
    # 1.1) 球员硬校验
    if not _card_player_match(card, title):
        return False, "wrong_player"

    # 2) 年份与产品线隔离
    if not _card_line_match(card, title):
        return False, "line_mismatch"

    # 3) 签字状态硬对齐
    if _card_wants_auto(card) != _sale_is_auto(title):
        return False, "auto_mismatch"

    # 4) 评级状态硬对齐（裸卡绝不混入 PSA10，PSA10 绝不混入裸卡/PSA9；国内非主流鉴真壳/小众9分壳允许对齐裸卡）
    c_gb = _grade_bucket(card)
    s_gb = _sale_grade_bucket(title)
    if c_gb != s_gb:
        _MINOR_DOMESTIC_SLABS = ("PCG", "CCG", "CCIC", "BGN", "GBTC", "PACG", "BCTC", "ASGC", "公博")
        c_grader_up = str(_get(card, "grader") or "").strip().upper()
        try:
            c_score_f = float(_get(card, "grade_score") or 0)
        except (TypeError, ValueError):
            c_score_f = 0.0
        minor_9_raw_ok = (c_grader_up in _MINOR_DOMESTIC_SLABS and 0 < c_score_f <= 9.0 and s_gb == "raw")
        bgn_auth_raw_ok = (c_gb == "raw" and ("BGN鉴真" in title or "鉴真卡" in title) and s_gb.startswith("BGN"))
        if not (minor_9_raw_ok or bgn_auth_raw_ok):
            return False, "grade_mismatch"

    # 4.5) 卡片八维硬身份锁（子系列 Insert vs Base + 18种表面纹理工艺互斥 + 显式卡号冲突否决）
    if _im is not None:
        im_ok, im_reason = _im.identity_match(card, title)
        if not im_ok:
            return False, im_reason

    number = str(_get(card, "card_number") or "").strip()
    denom = _denom_of(card)
    par_raw = str(_get(card, "parallel") or "").strip()
    if par_raw.lower() in ("", "refractor", "prizm", "base", "rr"):
        ct_fam = _parallel_family(_get(card, "card_type"))
        if ct_fam not in ("base", "silver_refractor", "rr", str(_get(card, "card_type") or "").strip().lower()):
            par_raw = ct_fam
        elif par_raw.lower() == "rr":
            par_raw = "base"
    # Topps Chrome Tennis 无编 Geometric Refractor Auto 本质是几何底纹基础签字，卖家标题只写「卡签/签字」，不强求银折/几何词
    if par_raw.lower() in ("refractor", "geometric refractor") and denom is None and _card_wants_auto(card) and "geometric" in ("%s %s" % (_get(card, "card_type") or "", par_raw)).lower():
        par_raw = "base"
    par = _parallel_family(par_raw)
    tier = str(_get(card, "tier_key") or "").strip()

    # 5) 限量编数硬对齐
    is_tcg_card = bool(_im is not None and _im.describe(card).get("is_tcg"))
    title_denoms = _extract_title_denoms(title, card=card)
    if not is_tcg_card:
        if denom is not None:
            if denom not in title_denoms:
                return False, "no_serial"
        else:
            # 无编卡严禁混入带限量编数的成交
            if title_denoms:
                return False, "unexpected_serial"

    # 6) 平行折射 / Case Hit / Base 互斥与锚点
    clean_for_color = _strip_context_noise(title, card)
    if tier == "case_hit":
        low = re.sub(r"[-_]+", " ", title.lower())
        ct_tokens = [w.lower() for w in re.findall(r"[A-Za-z][A-Za-z\s']{3,}|[\u4e00-\u9fff]{2,}",
                                                   str(_get(card, "card_type") or ""))
                     if w.lower() not in ("base", "refractor", "prizm", "insert", "case hit", "特卡", "特折")]
        im_tex_hit = bool(_im is not None and (_im.describe(card).get("textures") & _im.detect_textures(title, card)))
        im_sub_hit = bool(_im is not None and (_im.describe(card).get("subsets") & _im.detect_subsets(title)))
        if not (any(t and t in low for t in case_tokens) or any(t in low for t in ct_tokens) or im_tex_hit or im_sub_hit):
            return False, "no_case_hit"

    if par not in ("base", "", "serialized", "booklet"):
        ys_low_pe = _fold_ascii(str(_get(card, "year_set") or "")).lower()
        has_par_ok = _title_has_parallel(title, par_raw or par, card)
        # 2026 Topps Chrome Tennis 的 /250 粉紫折卖家混用粉折/紫折，且 /150、/250、/99、/50 在 Checklist 中同分母仅唯一颜色，个别卖家漏写颜色字
        if not has_par_ok and "tennis" in ys_low_pe and denom == 250 and par in ("pink", "purple"):
            has_par_ok = _title_has_parallel(title, "pink", card) or _title_has_parallel(title, "purple", card)
        if not has_par_ok and "tennis" in ys_low_pe and denom in (150, 199, 250, 299, 99, 50):
            # 若标题未写任何冲突异色且分母精准命中网球单一带编平行，豁免卖家漏写颜色字
            has_any_other_col = any(
                _title_hit_specific_family(clean_for_color, ofam)
                for ofam in ("black", "red", "orange", "gold", "green", "aqua", "blue", "purple", "pink", "yellow")
                if ofam != par
            )
            if not has_any_other_col:
                has_par_ok = True
        if not has_par_ok:
            return False, "no_parallel"
        # 有色折射互斥：例如本卡是 blue，标题不得同时是金折/绿折/橙折等异色（双色平行如 Aqua/Green、Purple/Green 豁免对应副色）
        if par in PARALLEL_TITLE_TOKENS and par not in ("silver_refractor", "refractor", "silver", "prizm", "sapphire", "tricolor", "dragon"):
            ct_par_low = ("%s %s" % (_get(card, "card_type") or "", _get(card, "parallel") or "")).lower()
            allow_fams = {par, "sapphire", "rr", "xfractor", "mojo", "cracked_ice", "white_sparkle", "tricolor", "dragon"}
            if "aqua/green" in ct_par_low or "aqua green" in ct_par_low:
                allow_fams.update(("aqua", "green", "blue"))
            if "purple/green" in ct_par_low or "purple green" in ct_par_low:
                allow_fams.update(("purple", "green"))
            if "red/blue" in ct_par_low or "blue/black" in ct_par_low or "black/white" in ct_par_low:
                allow_fams.update(("red", "blue", "black", "white"))
            if "tennis" in ys_low_pe and denom == 250 and par in ("pink", "purple"):
                allow_fams.update(("pink", "purple"))
            if "tennis" in ys_low_pe and denom == 50 and par == "gold":
                allow_fams.add("orange")
            allow_fams.update(("zebra", "logo_par", "speckle", "pandora"))
            for other_fam, _ in SPECIFIC_PARALLEL_TOKENS:
                if other_fam in allow_fams:
                    continue
                if _title_hit_specific_family(clean_for_color, other_fam):
                    return False, "parallel_conflict"
    elif par == "base" and denom is None and tier != "case_hit" and not is_tcg_card:
        card_type_raw = str(_get(card, "card_type") or "").strip().lower()
        is_insert = bool(card_type_raw and card_type_raw not in ("base", "普卡", "base set", ""))
        # 纯 Base 普卡严禁混入银折；但如果是特卡(Insert)，国内卡淘常称"特卡折射/银折"，允许泛折射词
        if not is_insert:
            if any(_token_in_text(tok, clean_for_color) for tok in GENERIC_REFRACTOR_TOKENS):
                return False, "parallel_in_base"
        for other_fam, _ in SPECIFIC_PARALLEL_TOKENS:
            if other_fam in ("sapphire", "rr"):
                continue
            if other_fam == "booklet" and card is not None and any(k in str(_get(card, "card_type") or "").lower() for k in ("booklet", "小书", "书卡")):
                continue
            if _title_hit_specific_family(clean_for_color, other_fam):
                return False, "parallel_in_base"

    hits = []
    if _title_has_number(title, number):
        hits.append("number")
    if denom is not None and denom in title_denoms:
        hits.append("serial")
    if par not in ("base", "") and _title_has_parallel(title, par_raw or par, card):
        hits.append("parallel")
    if tier == "case_hit":
        hits.append("case_hit")

    if hits:
        return True, "+".join(hits)
    if number and re.search(r"(?:#|NO\.?\s+)\s*[A-Za-z0-9\-]+", title, re.I):
        # 标题明确写了别的 #卡号 且与本卡卡号不符 → 拒绝异号卡（注意 NO. 必须紧跟数字或空格避免误匹配英文单词 Topps Now!）
        m_ex = re.findall(r"#\s*([A-Za-z0-9\-]+)|\bNO\.\s*([A-Za-z0-9\-]+)", title, re.I)
        ex_codes = {(a or b).lstrip("0").upper() for a, b in m_ex if (a or b)}
        if ex_codes and number.lstrip("#0").upper() not in ex_codes:
            return False, "wrong_card_number"
    return True, "six_dim_matched"


# ---------------------------------------------------------------- 模块二：矩阵
def _sale_title_tokens(title):
    return _norm(title)


def bind_sales_card_ids(conn, limit=20000):
    """把 market_sales 里 card_id 为空的成交按「六维桶键」规则回填到卡片。

    匹配强度（从严到宽，只接受命中即停的最强一条）：
      1) 球员命中 + 卡号命中 + 编数分母命中
      2) 球员命中 + 卡号命中
      3) 球员命中 + 编数分母命中 + 系列词命中
    只要候选多于 1 张卡就放弃（宁可漏，不可错绑）。
    """
    try:
        cards = [dict(r) for r in conn.execute(
            "SELECT card_id, player, year_set, card_number, parallel, serial,"
            "       grader, grade_score FROM cards")]
    except sqlite3.Error:
        return {"bound": 0, "scanned": 0, "ambiguous": 0}

    idx = []
    for c in cards:
        aliases = []
        name = str(c.get("player") or "")
        plain = re.sub(r"[（(][^）)]*[）)]", "", name).strip()
        for part in (plain, name):
            part = part.strip()
            if len(part) >= 2:
                aliases.append(_norm(part))
        m = re.search(r"[（(]([^）)]+)[）)]", name)
        if m:  # 括号里的英文名
            for token in re.split(r"[\s/]+", m.group(1)):
                if len(token) >= 3:
                    aliases.append(_norm(token))
        idx.append({
            "card_id": c["card_id"], "aliases": [a for a in aliases if a],
            "number": str(c.get("card_number") or "").strip().lower(),
            "denom": _denom_of(c), "series": _norm(c.get("year_set")),
        })

    try:
        rows = conn.execute(
            "SELECT id, title FROM market_sales"
            " WHERE card_id IS NULL OR TRIM(COALESCE(card_id,''))='' LIMIT ?",
            (int(limit),)).fetchall()
    except sqlite3.Error:
        return {"bound": 0, "scanned": 0, "ambiguous": 0}

    bound = ambiguous = 0
    for r in rows:
        sid = r[0]
        title = str(r[1] or "")
        if not title:
            continue
        tnorm = _sale_title_tokens(title)
        cands = []
        for rec in idx:
            if not rec["aliases"]:
                continue
            if not any(a and a in tnorm for a in rec["aliases"]):
                continue
            has_num = bool(rec["number"]) and _title_has_number(title, rec["number"])
            has_ser = _title_has_serial(title, rec["denom"])
            series_hit = bool(rec["series"]) and all(
                w in tnorm for w in [rec["series"][:6]] if w)
            score = (3 if has_num else 0) + (2 if has_ser else 0) + (1 if series_hit else 0)
            if score >= 2:
                cands.append((score, rec["card_id"]))
        if not cands:
            continue
        cands.sort(reverse=True)
        if len({c[1] for c in cands}) > 1 and cands[0][0] == cands[1][0]:
            ambiguous += 1
            continue
        conn.execute("UPDATE market_sales SET card_id=? WHERE id=?", (cands[0][1], sid))
        bound += 1
    conn.commit()
    return {"bound": bound, "scanned": len(rows), "ambiguous": ambiguous}


def learn_matrix(conn):
    """从 market_sales ⋈ cards 学「系列 × 档位」倍数（90 天加权中位数 ÷ base）。

    学习前先自动绑定 card_id，否则 JOIN 命中率极低（实测 <5%），矩阵覆盖上不去。
    """
    try:
        bind_info = bind_sales_card_ids(conn)
    except Exception as exc:
        logger.debug("自动绑定失败（不阻塞学习）：%s", exc)
        bind_info = {"bound": 0}
    rows = conn.execute(
        "SELECT c.year_set AS ys, c.tier_key AS tk, c.parallel AS par, c.serial AS ser,"
        "       m.price AS price, m.sold_date AS d"
        " FROM market_sales m JOIN cards c ON c.card_id = m.card_id"
        " WHERE m.price > 0").fetchall()
    buckets = {}
    for r in rows:
        ys = _norm(_get(r, "ys"))
        tier = str(_get(r, "tk") or "").strip()
        if not ys or not tier:
            continue
        days = _sale_age_days(_get(r, "d"))
        buckets.setdefault((ys, tier), []).append((float(_get(r, "price")), age_weight(days)))

    med = {}
    for (ys, tier), pairs in buckets.items():
        med[(ys, tier)] = (weighted_median(pairs), len(pairs))

    now = time.strftime("%Y-%m-%d %H:%M:%S")
    written = 0
    for (ys, tier), (value, n) in med.items():
        base_val = med.get((ys, "base"), (None, 0))[0]
        if not base_val or base_val <= 0:
            continue
        mult = round(value / base_val, 3)
        if not (0.05 <= mult <= 60):
            continue
        conn.execute(
            "INSERT INTO market_multiplier_matrix (series, tier_key, multiplier, sample_n, basis, updated_at)"
            " VALUES (?,?,?,?,?,?)"
            " ON CONFLICT(series, tier_key) DO UPDATE SET"
            " multiplier=excluded.multiplier, sample_n=excluded.sample_n,"
            " basis=excluded.basis, updated_at=excluded.updated_at",
            (ys, tier, mult, n, "learned_90d_wmedian" if n >= 3 else "learned_thin", now))
        written += 1
    conn.commit()
    return {"series_tier_pairs": written, "source_rows": len(rows),
            "sales_bound": bind_info.get("bound", 0)}


def matrix_lookup(conn, series_norm, tier):
    row = conn.execute(
        "SELECT multiplier, sample_n FROM market_multiplier_matrix WHERE series=? AND tier_key=?",
        (series_norm, tier)).fetchone()
    if row and float(row[0] or 0) > 0:
        return float(row[0]), int(row[1] or 0), "matrix"
    return None, 0, "none"


def _ladder_multiplier(bucket_label):
    return DEFAULT_LADDER.get(bucket_label, 1.0)


def matrix_infer(conn, card):
    """无同桶样本时的横向推演：同球员+同系列其它档位 × 阶梯倍数。"""
    player = _norm(re.sub(r"[（(][^）)]*[）)]", "", str(_get(card, "player") or "")))
    ys_norm = _norm(_get(card, "year_set"))
    target_bucket = _denom_bucket(_denom_of(card))
    if not player or not ys_norm:
        return None
    try:
        rows = conn.execute(
            "SELECT c.serial AS ser, m.price AS price, m.sold_date AS d"
            " FROM market_sales m JOIN cards c ON c.card_id = m.card_id"
            " WHERE m.price > 0 AND c.card_id <> ?"
            "   AND LOWER(REPLACE(COALESCE(c.year_set,''),' ','')) = ?"
            "   AND LOWER(COALESCE(c.player,'')) LIKE ?",
            (str(_get(card, "card_id") or ""), ys_norm.replace(" ", ""),
             "%" + str(_get(card, "player") or "").split("(")[0].strip().lower() + "%")).fetchall()
    except sqlite3.Error:
        rows = []

    by_bucket = {}
    for r in rows:
        den = _denom_of({"serial": _get(r, "ser")})
        label = _denom_bucket(den)
        by_bucket.setdefault(label, []).append(
            (float(_get(r, "price")), age_weight(_sale_age_days(_get(r, "d")))))
    if not by_bucket:
        return None

    # 兜底：market_sales 绑定 card_id 的比例很低（实测 <5%），
    # 改用「同球员 + 同系列」在库其它卡的现估值当参照，覆盖面大得多。
    if not by_bucket:
        try:
            others = conn.execute(
                "SELECT card_id, year_set, player, serial, est_raw_price FROM cards"
                " WHERE card_id <> ? AND COALESCE(status,'')!='已售出' AND est_raw_price > 0",
                (str(_get(card, "card_id") or ""),)).fetchall()
        except sqlite3.Error:
            others = []
        for r in others:
            if _norm(_get(r, "year_set")) != ys_norm:
                continue
            if player not in _norm(re.sub(r"[（(][^）)]*[）)]", "", str(_get(r, "player") or ""))):
                continue
            label = _denom_bucket(_denom_of({"serial": _get(r, "serial")}))
            by_bucket.setdefault(label, []).append((float(_get(r, "est_raw_price") or 0), 1.0))
        if by_bucket:
            logger.info("矩阵推演兜底：用同球员同系列在库卡估值作参照（%d 个档位）", len(by_bucket))

    target_mult = _ladder_multiplier(target_bucket)
    best = None
    for label, pairs in by_bucket.items():
        ref_mult = _ladder_multiplier(label)
        if not ref_mult or ref_mult <= 0:
            continue
        ref_val = weighted_median(pairs)
        if ref_val <= 0:
            continue
        est = ref_val * target_mult / ref_mult
        if best is None or pairs.__len__() > best["ref_n"]:
            best = {"value": round(est, 2), "ref_bucket": label, "ref_value": ref_val,
                    "ref_n": len(pairs), "multiplier": round(target_mult / ref_mult, 3)}
    return best


# ---------------------------------------------------------------- 模块三：接口
def build_router(ctx, fastapi):
    APIRouter = fastapi.APIRouter
    Form = fastapi.Form
    HTTPException = fastapi.HTTPException
    router = APIRouter()

    @router.post("/api/cards/{card_id}/verify")
    def verify_card(card_id: str, price_lock_floor: float = Form(-1.0),
                    note: str = Form("")):
        """人工确认无误：打 is_verified=1；floor>=0 时更新保护下限。

        不改变 est_raw_price（如需改价请走「采纳」）。
        """
        conn = ctx.conn()
        try:
            row = conn.execute("SELECT * FROM cards WHERE card_id=?", (card_id,)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="卡片不存在")
            now = time.strftime("%Y-%m-%d %H:%M:%S")
            floor = float(_get(row, "price_lock_floor") or 0)
            if price_lock_floor is not None and price_lock_floor >= 0:
                floor = float(price_lock_floor)
            conn.execute("UPDATE cards SET is_verified=1, price_lock_floor=?, verified_at=?,"
                         " low_confidence=0, updated_at=? WHERE card_id=?",
                         (floor, now, now, card_id))
            conn.execute(
                "INSERT INTO valuation_feedback_log (card_id, field, old_value, new_value,"
                " radar_value, final_value, source) VALUES (?,?,?,?,?,?,?)",
                (card_id, "verify", "", str(floor),
                 float(_get(row, "est_raw_price") or 0),
                 float(_get(row, "est_raw_price") or 0), "verify"))
            conn.commit()
        finally:
            conn.close()
        return {"status": "success", "card_id": card_id, "is_verified": 1,
                "price_lock_floor": floor, "note": note}

    @router.post("/api/maintenance/learn-matrix")
    def api_learn_matrix():
        conn = ctx.conn()
        try:
            return {"status": "success", **learn_matrix(conn)}
        finally:
            conn.close()

    @router.post("/api/maintenance/aggregate-noise")
    def api_aggregate_noise(min_hits: int = 20, min_cards: int = 3):
        conn = ctx.conn()
        try:
            return {"status": "success", **aggregate_noise(conn, min_hits, min_cards)}
        finally:
            conn.close()

    @router.get("/api/pricing/sku-bucket")
    def api_sku_bucket(card_id: str = ""):
        conn = ctx.conn()
        try:
            row = conn.execute("SELECT * FROM cards WHERE card_id=?", (card_id,)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="卡片不存在")
            return {"status": "success", "card_id": card_id,
                    "bucket": list(bucket_key(row)),
                    "denominator": _denom_of(row),
                    "grade": _grade_bucket(row)}
        finally:
            conn.close()

    @router.get("/api/pricing/source-map")
    def api_source_map():
        """给前端用的「判定来源」映射：card_id → {label, note, verified}。"""
        conn = ctx.conn()
        sales_map = {}
        try:
            rows = conn.execute(
                "SELECT card_id, valuation_note, valuation_status, is_verified,"
                "       price_lock_floor, est_raw_price FROM cards WHERE COALESCE(status,'')!='已售出'"
            ).fetchall()
            for sr in conn.execute(
                "SELECT card_id, "
                "SUM(CASE WHEN LOWER(COALESCE(source,''))='ebay_manual' THEN 1 ELSE 0 END) AS eb_cnt, "
                "COUNT(*) AS tot_cnt "
                "FROM market_sales WHERE anchor_ok=1 AND price>0 AND COALESCE(card_id,'')!='' "
                "GROUP BY card_id"
            ).fetchall():
                sales_map[str(sr[0])] = (int(sr[1] or 0), int(sr[2] or 0))
        except sqlite3.Error:
            rows = []
        finally:
            conn.close()
        out = {}
        for r in rows:
            cid = str(_get(r, "card_id"))
            note = str(_get(r, "valuation_note") or "")
            lbl = source_label(note, str(_get(r, "valuation_status") or ""))
            if lbl == "—":
                eb_cnt, tot_cnt = sales_map.get(cid, (0, 0))
                if eb_cnt > 0 and tot_cnt > eb_cnt:
                    lbl = "卡淘 + eBay 实盘"
                elif eb_cnt > 0:
                    lbl = "130point/eBay 实盘"
                elif tot_cnt > 0:
                    lbl = "卡淘同款实盘"
                elif float(_get(r, "est_raw_price") or 0) > 0:
                    lbl = "人工估值"
            out[cid] = {
                "label": lbl,
                "note": note[:120],
                "verified": int(_get(r, "is_verified") or 0),
                "floor": float(_get(r, "price_lock_floor") or 0),
            }
        return {"status": "success", "count": len(out), "items": out}

    @router.post("/api/maintenance/bind-sales")
    def api_bind_sales(limit: int = 20000):
        conn = ctx.conn()
        try:
            return {"status": "success", **bind_sales_card_ids(conn, limit)}
        finally:
            conn.close()

    @router.get("/api/maintenance/status")
    def api_maintenance_status():
        conn = ctx.conn()
        try:
            st = _state_get(conn, "last_weekly_run")
            return {"status": "success", "last_weekly_run": st,
                    "matrix_rows": conn.execute(
                        "SELECT COUNT(*) FROM market_multiplier_matrix").fetchone()[0],
                    "noise_words": conn.execute(
                        "SELECT COUNT(*) FROM noise_blacklist WHERE active=1").fetchone()[0]}
        finally:
            conn.close()

    @router.get("/api/pricing/comp-samples")
    def api_comp_samples(card_id: str = "", limit: int = 30):
        """把一张卡的归档成交池按八维身份严格拆成「同款(参与估值)」与「相关异版(仅供参考，不进主列表)」。"""
        conn = ctx.conn()
        try:
            row = conn.execute("SELECT * FROM cards WHERE card_id=?", (card_id,)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="卡片不存在")
            case_tokens = _case_tokens(conn)
            noise_words = _active_noise_words(conn)
            player_full = str(_get(row, "player") or "").strip()
            rows = conn.execute(
                "SELECT item_id, title, price, sold_date, bid_count, url, source, anchor_ok FROM market_sales "
                "WHERE price > 0 AND (card_id = ? OR (player_hint != '' AND player_hint = ?)) "
                "ORDER BY CASE WHEN card_id = ? THEN 0 ELSE 1 END, sold_date DESC, id DESC LIMIT 400",
                (card_id, player_full, card_id),
            ).fetchall()
        finally:
            conn.close()
        # 始终动态取 sys.modules['pricing_engine_v1']，使 /api/maintenance/reload 热重载后无需重启容器即走最新规则
        _live_pe = sys.modules.get("pricing_engine_v1")
        _check_fn = getattr(_live_pe, "anchor_check", anchor_check)
        same, related = [], []
        seen = set()
        for r in rows:
            iid = str(_get(r, "item_id") or "")
            title = str(_get(r, "title") or "")
            price = float(_get(r, "price") or 0)
            sig = iid or (title.lower(), round(price, 2))
            if sig in seen:
                continue
            seen.add(sig)
            item = {
                "item_id": iid,
                "title": title,
                "price": price,
                "date": str(_get(r, "sold_date") or "")[:16],
                "url": str(_get(r, "url") or ""),
            }
            src_val = str(_get(r, "source") or "").lower()
            is_manual_anchor = (int(_get(r, "anchor_ok") or 0) == 1 and src_val in ("manual", "ebay_manual"))
            if is_manual_anchor:
                ok, why = True, "manual_anchor"
            else:
                ok, why = _check_fn(row, {"title": title, "price": price, "bid_count": _get(r, "bid_count")},
                                    case_tokens, noise_words=noise_words)
            if ok:
                item["reason"] = "ok"
                same.append(item)
            elif _im is not None and _card_player_match(row, title) and _card_line_match(row, title):
                rel = _im.relevance(row, title)
                item["reason"] = why
                if rel["tier"] == "related" or why in ("subset_mismatch", "unexpected_texture", "texture_conflict", "missing_texture", "insert_in_base", "serial_mismatch"):
                    related.append(item)
        return {
            "status": "success",
            "card_id": card_id,
            "identity": _im.describe(row) if _im else {},
            "cardhobby_queries": _im.cardhobby_queries(row) if _im else [],
            "same_count": len(same),
            "related_count": len(related),
            "total": len(same) + len(related),
            "same": same[:max(1, limit)],
            "related": related[:max(1, limit)],
        }

    @router.get("/api/fx/usd-cny")
    def api_fx_usd_cny(force: bool = False):
        info = get_live_usd_cny_rate(ctx.db_path, force=bool(force))
        return {"status": "success", **info}

    @router.get("/api/tampermonkey/130point.user.js")
    def api_tampermonkey_130point():
        from fastapi.responses import Response
        js_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cardvault_130point_sync.user.js")
        if os.path.exists(js_path):
            with open(js_path, "r", encoding="utf-8") as fh:
                body = fh.read()
        else:
            body = "// Script not found on server"
        return Response(content=body, media_type="application/javascript; charset=utf-8")

    @router.post("/api/sales/import-130point")
    async def api_import_130point(request: fastapi.Request):
        try:
            payload = await request.json()
        except Exception:
            raise fastapi.HTTPException(status_code=400, detail="请求体需为 JSON")
        return import_130point_sales(ctx, payload)

    @router.post("/api/maintenance/reload")
    def api_reload():
        import importlib
        import sys as _sys
        out = {}
        for mod_name in ("identity_match", "pricing_engine_v1", "checklist_anchor_v35", "pregrade_bridge"):
            if mod_name in _sys.modules:
                importlib.reload(_sys.modules[mod_name])
                out[mod_name] = "reloaded"
        # 热替换现有 FastAPI 路由与 main 命名空间钩子，让新代码 100% 立即接管而无需重启容器
        pe_new = _sys.modules.get("pricing_engine_v1")
        ca_new = _sys.modules.get("checklist_anchor_v35")
        pg_new = _sys.modules.get("pregrade_bridge")
        app_obj = ctx.ns.get("app")
        target_ns_list = [ctx.ns]
        if app_obj is not None:
            for r in getattr(app_obj, "routes", []):
                p = getattr(r, "path", "")
                ep = getattr(r, "endpoint", None)
                if p in ("/api/cards", "/api/cards/{card_id}") and ep is not None and hasattr(ep, "__globals__"):
                    g = ep.__globals__
                    if all(g is not existing_g for existing_g in target_ns_list):
                        target_ns_list.append(g)
        if ca_new is not None:
            if hasattr(ca_new, "rebind_runtime_hooks"):
                for g in target_ns_list:
                    out["cv35_rebound"] = ca_new.rebind_runtime_hooks(g)
            elif hasattr(ca_new, "attach"):
                for g in target_ns_list:
                    out["cv35_reattached"] = ca_new.attach(g)
            if hasattr(ca_new, "invalidate_quotes_cache"):
                ca_new.invalidate_quotes_cache()
        if pe_new is not None and app_obj is not None:
            new_router = pe_new.build_router(ctx, fastapi)
            new_paths = {getattr(nr, "path", "") for nr in new_router.routes}
            app_obj.router.routes[:] = [
                r for r in app_obj.router.routes if getattr(r, "path", "") not in new_paths
            ]
            app_obj.include_router(new_router)
            if pg_new is not None and hasattr(pg_new, "attach"):
                pg_paths = {"/api/cards/{card_id}/pregrade", "/api/cards/{card_id}/pregrade/report", "/api/pregrade/leaderboard"}
                app_obj.router.routes[:] = [
                    r for r in app_obj.router.routes if getattr(r, "path", "") not in pg_paths
                ]
                out["pregrade_reattached"] = pg_new.attach(ctx.ns)
            app_obj.middleware_stack = app_obj.build_middleware_stack()
            out["router_hot_swapped"] = True
        return {"status": "success", "reloaded": out}

    return router


NOISE_HINTS = ("空卡砖", "磁吸卡砖", "空盒", "卡膜", "代购定金", "运费链接", "补邮链接", "差价链接", "定金",
               "空保护壳", "九宫格卡册", "活页卡册", "收藏卡册", "空包", "众筹", "团购", "求购", "回收", "拼单",
               "预定", "押金", "补差价", "无卡片", "仅外盒", "仅包装", "包装盒", "贴纸包",
               "海报", "画册", "手办", "模型", "正品球衣", "球迷版球衣", "球员版球衣", "签名照")


def aggregate_noise(conn, min_hits=5, min_cards=2):
    """从 anchor_reject_log 聚合高频噪音词 → noise_blacklist。"""
    try:
        rows = conn.execute(
            "SELECT title, card_id FROM anchor_reject_log").fetchall()
    except sqlite3.Error:
        return {"added": 0, "scanned": 0}
    stat = {}
    for r in rows:
        title = str(_get(r, "title") or "")
        cid = str(_get(r, "card_id") or "")
        for word in NOISE_HINTS:
            if word in title:
                s = stat.setdefault(word, {"hits": 0, "cards": set()})
                s["hits"] += 1
                s["cards"].add(cid)
    added = 0
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    for word, s in stat.items():
        if s["hits"] >= min_hits and len(s["cards"]) >= min_cards:
            conn.execute(
                "INSERT INTO noise_blacklist (word, reason, hit_count, active, updated_at)"
                " VALUES (?,?,?,1,?) ON CONFLICT(word) DO UPDATE SET"
                " hit_count=excluded.hit_count, updated_at=excluded.updated_at",
                (word, "anchor_reject_auto", s["hits"], now))
            added += 1
    conn.commit()
    return {"added": added, "scanned": len(rows)}


# ---------------------------------------------------------------- 海外 130point / eBay 实时汇率与智能入库
_FX_MEM_CACHE = {"rate": 0.0, "ts": 0.0, "source": "init"}
_MONTH_MAP = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}


def get_live_usd_cny_rate(db_path="", force=False):
    """获取实时 USD->CNY 汇率（12小时内存缓存 + 本地持久化缓存 + 断网兜底 6.70）。"""
    import urllib.request
    now = time.time()
    if not force and _FX_MEM_CACHE["rate"] > 0 and (now - _FX_MEM_CACHE["ts"]) < 43200:
        return {"rate": _FX_MEM_CACHE["rate"], "source": _FX_MEM_CACHE["source"], "updated_ts": int(_FX_MEM_CACHE["ts"])}

    cache_file = os.path.join(os.path.dirname(db_path), "fx_usd_cny.json") if db_path else ""
    try:
        req = urllib.request.Request("https://open.er-api.com/v6/latest/USD", headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=3.5) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        r = float((data.get("rates") or {}).get("CNY") or 0)
        if 5.5 <= r <= 8.5:
            r = round(r, 4)
            _FX_MEM_CACHE.update({"rate": r, "ts": now, "source": "live_er_api"})
            if cache_file:
                try:
                    with open(cache_file, "w", encoding="utf-8") as fh:
                        json.dump({"rate": r, "ts": int(now), "source": "live_er_api"}, fh)
                except OSError:
                    pass
            return {"rate": r, "source": "live_er_api", "updated_ts": int(now)}
    except Exception as exc:
        logger.debug("实时汇率拉取降级本地缓存：%s", exc)

    if cache_file and os.path.exists(cache_file):
        try:
            with open(cache_file, "r", encoding="utf-8") as fh:
                saved = json.load(fh)
            r = float(saved.get("rate") or 0)
            if 5.5 <= r <= 8.5:
                _FX_MEM_CACHE.update({"rate": r, "ts": now, "source": "cached_file"})
                return {"rate": r, "source": "cached_file", "updated_ts": int(saved.get("ts") or now)}
        except Exception:
            pass

    _FX_MEM_CACHE.update({"rate": 6.70, "ts": now, "source": "fallback_6.7"})
    return {"rate": 6.70, "source": "fallback_6.7", "updated_ts": int(now)}


def _norm_any_date(raw_date):
    s = str(raw_date or "").strip()
    if not s:
        return time.strftime("%Y-%m-%d")
    m_iso = re.search(r"(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})", s)
    if m_iso:
        return "%04d-%02d-%02d" % (int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
    # e.g. '24 Nov 2026' or 'Mon 24 Nov 2026'
    m_dmy = re.search(r"\b(\d{1,2})\s+([A-Za-z]{3,9})\s+(20\d{2})\b", s)
    if m_dmy and m_dmy.group(2).lower() in _MONTH_MAP:
        return "%04d-%02d-%02d" % (int(m_dmy.group(3)), _MONTH_MAP[m_dmy.group(2).lower()], int(m_dmy.group(1)))
    # e.g. 'Nov 24, 2026'
    m_mdy = re.search(r"\b([A-Za-z]{3,9})\s+(\d{1,2}),?\s+(20\d{2})\b", s)
    if m_mdy and m_mdy.group(1).lower() in _MONTH_MAP:
        return "%04d-%02d-%02d" % (int(m_mdy.group(3)), _MONTH_MAP[m_mdy.group(1).lower()], int(m_mdy.group(2)))
    return time.strftime("%Y-%m-%d")


def _canonical_card_en_title(card):
    if not card:
        return "Manual Sold Comp"
    sq = str(_get(card, "search_query") or "").strip()
    if sq and not re.search(r"[\u4e00-\u9fff]", sq):
        return sq
    ys = str(_get(card, "year_set") or "").strip()
    p_raw = str(_get(card, "player") or "")
    m_en = re.search(r"[（(]([^）)]+)[）)]", p_raw)
    p_en = m_en.group(1).strip() if m_en else p_raw.strip()
    ct = str(_get(card, "card_type") or "").strip()
    par = str(_get(card, "parallel") or "").strip()
    cn = str(_get(card, "card_number") or "").strip()
    ser = str(_get(card, "serial") or "").strip()
    parts = [ys, p_en, ct]
    if par and par.lower() not in ("base", ct.lower()):
        parts.append(par)
    if cn and cn not in ct:
        parts.append("#" + cn.lstrip("#"))
    if ser and ser not in ct and ser not in par:
        parts.append(ser)
    return re.sub(r"\s+", " ", " ".join(x for x in parts if x)).strip()


def _parse_single_130_block(ch, card=None, fallback_date=""):
    """解析单条 130point 多行/单行块或 eBay 链接文本（兼容无 $ 符号的 '659.00 USD'、Best Offer、TSV 表格行）。"""
    # 1) 先剥离被划掉的原挂牌价（List Price / Original Price / Asking Price），绝不误取挂牌价！
    clean_ch = re.sub(
        r"(?:List\s*Price|Original\s*Price|Asking\s*Price|Buy\s*It\s*Now\s*Price)\s*[:：]?\s*(?:[A-Z]{1,3}\s*)?\$?\s*[0-9,]+(?:\.\d+)?\s*(?:USD|GBP|EUR|CAD|AUD)?",
        " ", ch, flags=re.I,
    )

    # 2) 提取 eBay URL 与 Item ID（同时尝试从带标题 slug 的 URL 如 /itm/2026-Topps-Royalty-.../377640820290 提取标题）
    ebay_id = ""
    url = ""
    slug_title = ""
    m_url = re.search(r"https?://(?:www\.)?ebay\.[a-z.]+/itm/(?:([^/\s?#]+)/)?(\d{9,15})", ch, re.I)
    if m_url:
        raw_slug = m_url.group(1) or ""
        ebay_id = m_url.group(2)
        url = f"https://www.ebay.com/itm/{ebay_id}"
        if raw_slug and not raw_slug.isdigit() and len(raw_slug) > 8:
            try:
                import urllib.parse as _up
                slug_title = re.sub(r"[-_+]+", " ", _up.unquote(raw_slug)).strip()
            except Exception:
                slug_title = re.sub(r"[-_+]+", " ", raw_slug).strip()
    else:
        m_id = re.search(r"(?:itm/|item=|item\s*(?:id|number|#)?\s*[:：]?\s*)(\d{10,15})\b", ch, re.I)
        if m_id:
            ebay_id = m_id.group(1)
            url = f"https://www.ebay.com/itm/{ebay_id}"
        else:
            m_ch_url = re.search(r"(https?://(?:www\.)?cardhobby\.com\.cn/\S+)", ch, re.I)
            if m_ch_url:
                url = m_ch_url.group(1)

    s_type = "best_offer" if re.search(r"best\s*offer|offer\s*accepted|议价", ch, re.I) else (
        "auction" if re.search(r"\bbids?\b|auction|竞拍", ch, re.I) else "fixed"
    )
    m_bids = re.search(r"(?:bids?\s*[:：]?\s*(\d+)|(\d+)\s*bids?)", ch, re.I)
    bids = int(m_bids.group(1) or m_bids.group(2)) if m_bids else 0

    # 3) 多优先级提取价格与币种（支持有 $ 或无 $ 的 '659.00 USD' / 'Approx. $659 USD' / 'USD 659' / 'CNY 4396'）
    m_approx_usd = re.search(r"Approx\.?\s*[:：]?\s*(?:US\s*)?\$?\s*([0-9][0-9,]*(?:\.\d+)?)\s*USD\b", clean_ch, re.I)
    m_bo_usd = re.search(
        r"(?:Best\s*Offer(?:\s*Accepted)?|Accepted\s*Price|Sale\s*Price|Sold\s*(?:For|Price)?|Winning\s*Bid|Price)\s*[:：]?\s*"
        r"(?:(?:US\s*\$|\$|USD)\s*([0-9][0-9,]*(?:\.\d+)?)|([0-9][0-9,]*(?:\.\d+)?)\s*USD\b)",
        clean_ch, re.I,
    )
    m_any_usd = re.search(
        r"(?:US\s*\$\s*|(?<![A-Za-z])\$\s*|\bUSD\s*)([0-9][0-9,]*(?:\.\d+)?)|([0-9][0-9,]*(?:\.\d+)?)\s*(?:USD|US\s*Dollars?|美元)\b",
        clean_ch, re.I,
    )
    m_any_cny = re.search(
        r"(?:¥|￥|\bCNY\s*|\bRMB\s*)([0-9][0-9,]*(?:\.\d+)?)|([0-9][0-9,]*(?:\.\d+)?)\s*(?:CNY|RMB|人民币|元)\b|^([0-9]+(?:\.\d+)?)$",
        clean_ch.strip(), re.I,
    )

    currency = "CNY"
    amount = 0.0
    if m_approx_usd:
        currency = "USD"
        amount = float(m_approx_usd.group(1).replace(",", ""))
    elif m_bo_usd:
        currency = "USD"
        amount = float((m_bo_usd.group(1) or m_bo_usd.group(2)).replace(",", ""))
    elif m_any_usd:
        currency = "USD"
        amount = float((m_any_usd.group(1) or m_any_usd.group(2)).replace(",", ""))
    elif ebay_id:
        # 贴了 eBay 链接且旁边带裸数字（如 'https://www.ebay.com/itm/377640820290 659'）
        stripped_url_date = re.sub(r"https?://\S+|20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}|\b\d{10,15}\b", " ", clean_ch)
        m_bare = re.search(r"(?<![/#0-9])([0-9][0-9,]*(?:\.\d+)?)(?![0-9])", stripped_url_date)
        if m_bare:
            currency = "USD"
            amount = float(m_bare.group(1).replace(",", ""))
    elif m_any_cny:
        currency = "CNY"
        amount = float((m_any_cny.group(1) or m_any_cny.group(2) or m_any_cny.group(3)).replace(",", ""))

    if amount <= 0:
        return None

    has_date_tok = bool(re.search(r"20\d{2}|Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec", ch, re.I))
    d_str = _norm_any_date(ch if has_date_tok else fallback_date)

    # 4) 提取干净标题：逐行挑选最像球星卡标题的行（排除纯日期/纯价格/纯链接元数据行）
    cand_lines = []
    for ln in re.split(r"\r?\n|\t+", ch):
        s_ln = re.sub(r"https?://\S+", " ", ln).strip()
        if not s_ln:
            continue
        if re.match(r"^(?:Sale\s*Date|Sold(?:\s*Date)?|Date|List\s*Price|Sale\s*Price|Best\s*Offer|Price|Bids?|Shipping|Item\s*(?:ID|#)|Seller)\s*[:：]", s_ln, re.I):
            continue
        if re.match(r"^(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)?\s*(?:\d{1,2}\s+[A-Za-z]{3,9}\s+20\d{2}|[A-Za-z]{3,9}\s+\d{1,2},?\s+20\d{2}|20\d{2}-\d{2}-\d{2})$", s_ln, re.I):
            continue
        s_ln_clean = re.sub(
            r"(?:Best\s*Offer(?:\s*Accepted)?|Sale\s*Price|List\s*Price|Approx\.?)\s*[:：]?\s*[^\n]*|"
            r"(?:US\s*)?\$\s*[0-9,]+(?:\.\d+)?\s*(?:USD)?|\b[0-9,]+(?:\.\d+)?\s*(?:USD|GBP|EUR|CAD|AUD|CNY|RMB|美元|元)\b",
            " ", s_ln, flags=re.I,
        )
        s_ln_clean = re.sub(r"\s+", " ", s_ln_clean).strip(" -|·,，")
        if len(s_ln_clean) >= 10 and re.search(r"[A-Za-z\u4e00-\u9fff]{3,}", s_ln_clean):
            cand_lines.append(s_ln_clean)

    rem_title = max(cand_lines, key=len) if cand_lines else (slug_title if len(slug_title) >= 10 else _canonical_card_en_title(card))

    return {
        "item_id": f"ebay-{ebay_id}" if ebay_id else "",
        "title": rem_title,
        "price_usd": amount if currency == "USD" else 0.0,
        "price_cny": amount if currency == "CNY" else 0.0,
        "currency": currency,
        "sold_date": d_str,
        "sale_type": s_type,
        "bid_count": bids,
        "url": url,
    }


def parse_130point_raw_text(raw_text, card=None, fallback_date=""):
    """智能切分并解析 130point 单条多行块、整页多条记录、TSV 表格行或快捷文本。"""
    text = str(raw_text or "").strip()
    if not text:
        return []

    # 判断是多条记录还是单条多行记录：
    # 1) 出现 >=2 次 Sale Date / Sold Date 块头 -> 按块头切分
    if len(re.findall(r"(?:Sale\s*Date|Sold\s*Date)\s*[:：]", text, re.I)) >= 2:
        chunks = [c.strip() for c in re.split(r"(?=(?:Sale\s*Date|Sold\s*Date)\s*[:：])", text, flags=re.I) if c.strip()]
    else:
        # 2) 检查是否每一非空行本身都同时含“长标题 + 价格”（如 DataTables 框选复制的 TSV 多行）
        non_empty_lines = [ln.strip() for ln in re.split(r"\r?\n", text) if ln.strip()]
        self_contained = [
            ln for ln in non_empty_lines
            if len(ln) >= 20 and re.search(r"(?:\$\s*[0-9]|[0-9]\s*(?:USD|CNY|RMB|美元|元)\b)", ln, re.I)
            and not re.match(r"^(?:List\s*Price|Sale\s*Price|Best\s*Offer|Price)\s*[:：]", ln, re.I)
        ]
        if len(non_empty_lines) >= 2 and len(self_contained) == len(non_empty_lines):
            chunks = non_empty_lines
        elif "\n\n" in text and len(re.findall(r"(?:\$\s*[0-9]|[0-9]\s*USD\b)", text, re.I)) >= 2:
            # 空行分隔的多段记录
            chunks = [c.strip() for c in re.split(r"\n\s*\n+", text) if c.strip()]
        else:
            # 单条多行记录（例如第1行标题、第2行日期、第3行 List Price、第4行 Best Offer Accepted: 659.00 USD）合并整体解析！
            chunks = [text]

    parsed = []
    for ch in chunks:
        item = _parse_single_130_block(ch, card=card, fallback_date=fallback_date)
        if item is not None:
            parsed.append(item)
    return parsed


def import_130point_sales(ctx, payload):
    """统一接收来自 130point 油猴插件或详情页弹窗粘贴的海外/手动成交，实时汇率换算并入库。"""
    card_id = str(payload.get("card_id") or "").strip()
    raw_text = str(payload.get("raw_text") or "").strip()
    fallback_date = str(payload.get("sold_date") or "").strip()
    strict_filter = bool(payload.get("strict_filter", True))
    adopt_val = bool(payload.get("adopt_valuation", False))
    custom_fx = float(payload.get("fx_rate") or 0)

    fx_info = get_live_usd_cny_rate(ctx.db_path)
    fx_rate = round(custom_fx, 4) if 5.5 <= custom_fx <= 8.5 else float(fx_info["rate"])

    conn = ctx.conn()
    try:
        card = None
        if card_id:
            r_c = conn.execute("SELECT * FROM cards WHERE card_id = ?", (card_id,)).fetchone()
            if r_c is None:
                return {"status": "error", "detail": f"找不到卡片 {card_id}"}
            card = dict(r_c)

        items = list(payload.get("items") or [])
        if raw_text:
            parsed_from_text = parse_130point_raw_text(raw_text, card=card, fallback_date=fallback_date)
            items.extend(parsed_from_text)
            # 若用户只在特定卡片弹窗录入单条成交，默认信任用户确认的该笔同款（除非勾选了整页严格过滤且超过 1 条）
            if card is not None and len(parsed_from_text) == 1 and "strict_filter" not in payload:
                strict_filter = False

        if not items:
            return {"status": "error", "detail": "未识别到有效的成交价格，请输入如 $659 或粘贴 130point 记录"}

        all_cards = [dict(r) for r in conn.execute("SELECT * FROM cards").fetchall()] if card is None else [card]
        case_tokens = _case_tokens(conn)
        noise_words = _active_noise_words(conn)
        now_s = time.strftime("%Y-%m-%d %H:%M:%S")

        imported = 0
        rejected = 0
        imported_rows = []

        for idx, it in enumerate(items):
            title = str(it.get("title") or "").strip() or _canonical_card_en_title(card)
            cur_code = str(it.get("currency") or ("USD" if float(it.get("price_usd") or 0) > 0 else "CNY")).upper()
            if cur_code == "USD":
                orig_p = float(it.get("price_usd") or it.get("orig_price") or it.get("price") or 0)
                rmb_p = round(orig_p * fx_rate, 2)
                row_fx = fx_rate
            else:
                orig_p = float(it.get("price_cny") or it.get("price") or 0)
                rmb_p = round(orig_p, 2)
                row_fx = 1.0
            if rmb_p <= 0:
                continue

            d_str = _norm_any_date(it.get("sold_date") or fallback_date)
            url = str(it.get("url") or "").strip()
            iid = str(it.get("item_id") or "").strip()
            if not iid and url:
                m_e = re.search(r"/itm/(?:[^/?#]+/)?(\d{9,15})", url)
                if m_e:
                    iid = f"ebay-{m_e.group(1)}"
            is_ebay = (cur_code == "USD") or ("ebay." in url.lower()) or iid.startswith("ebay-")
            if not iid:
                prefix = "130p" if is_ebay else "manual"
                sig_hash = abs(hash((title.lower(), round(orig_p, 2), d_str))) % 100000000
                iid = f"{prefix}-{d_str.replace('-', '')}-{sig_hash}"

            s_type = str(it.get("sale_type") or "").strip()
            bids = int(it.get("bid_count") or 0)

            matched_card = card
            if matched_card is None:
                # 全库自动寻找唯一通过八维锁的卡片
                hits_c = [
                    c_cand for c_cand in all_cards
                    if anchor_check(c_cand, {"title": title, "price": rmb_p, "bid_count": bids or 1}, case_tokens, noise_words=noise_words)[0]
                ]
                if len(hits_c) == 1:
                    matched_card = hits_c[0]
                else:
                    rejected += 1
                    continue
            elif strict_filter:
                ok, _ = anchor_check(matched_card, {"title": title, "price": rmb_p, "bid_count": bids or 1}, case_tokens, noise_words=noise_words)
                if not ok:
                    rejected += 1
                    continue

            src_val = "ebay" if is_ebay else "manual"
            if not strict_filter and is_ebay:
                src_val = "ebay_manual"

            conn.execute(
                "INSERT INTO market_sales "
                "(item_id, keyword, title, price, sold_date, bid_count, url, player_hint, card_id, source, archived_at, first_seen_at, anchor_ok, currency, orig_price, fx_rate, sale_type) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1,?,?,?,?) "
                "ON CONFLICT(item_id) DO UPDATE SET "
                "title=excluded.title, price=excluded.price, sold_date=excluded.sold_date, url=excluded.url, "
                "card_id=excluded.card_id, source=excluded.source, anchor_ok=1, currency=excluded.currency, "
                "orig_price=excluded.orig_price, fx_rate=excluded.fx_rate, sale_type=excluded.sale_type",
                (
                    iid, "130point" if is_ebay else "manual", title, rmb_p, d_str, bids, url,
                    matched_card.get("player") or "", matched_card["card_id"], src_val,
                    now_s, now_s, cur_code, orig_p, row_fx, s_type,
                ),
            )
            imported += 1
            imported_rows.append({"item_id": iid, "card_id": matched_card["card_id"], "price_rmb": rmb_p, "orig_price": orig_p, "currency": cur_code, "sold_date": d_str})

        updated_est_rmb = 0
        if imported > 0 and adopt_val and card is not None:
            ca_mod = sys.modules.get("checklist_anchor_v35")
            if ca_mod is not None:
                db_rows = conn.execute(
                    "SELECT item_id, keyword, title, price, sold_date, bid_count, url, source, currency, orig_price, fx_rate, sale_type "
                    "FROM market_sales WHERE card_id = ? AND anchor_ok = 1 AND price > 0 ORDER BY sold_date DESC, id DESC LIMIT 40",
                    (card["card_id"],),
                ).fetchall()
                q_new = ca_mod._build_quote_from_db_rows(db_rows, card)
                if q_new and q_new.get("median_rmb", 0) > 0:
                    if imported_rows and imported_rows[0]["currency"] == "USD" and q_new.get("ebay_median_rmb", 0) > 0:
                        updated_est_rmb = int(round(imported_rows[0]["price_rmb"] if len(imported_rows) == 1 else q_new["ebay_median_rmb"]))
                        usd_disp = imported_rows[0]["orig_price"] if len(imported_rows) == 1 else q_new.get("ebay_median_usd")
                        note_str = f"采纳 130point/eBay 行情 ¥{updated_est_rmb} (${usd_disp} × {fx_rate})"
                    else:
                        updated_est_rmb = int(round(q_new["latest_rmb"] if q_new["sample_count"] == 1 else q_new["median_rmb"]))
                        note_str = f"采纳同款实售行情 ¥{updated_est_rmb}"
                    conn.execute(
                        "UPDATE cards SET est_raw_price = ?, valuation_status = 'quoted', valuation_note = ?, updated_at = ? WHERE card_id = ?",
                        (float(updated_est_rmb), note_str, now_s, card["card_id"]),
                    )
                    try:
                        conn.execute(
                            "INSERT INTO card_price_history (card_id, timestamp, median_rmb, sample_count, grade_bucket, basis) VALUES (?,?,?,?,?,?)",
                            (card["card_id"], now_s, float(updated_est_rmb), int(q_new["sample_count"]), q_new.get("grade_bucket") or "raw", "ebay_130point"),
                        )
                    except sqlite3.Error:
                        pass

        conn.commit()
    finally:
        conn.close()

    ca_mod = sys.modules.get("checklist_anchor_v35")
    if ca_mod is not None and hasattr(ca_mod, "invalidate_quotes_cache"):
        ca_mod.invalidate_quotes_cache()

    return {
        "status": "success",
        "imported": imported,
        "rejected": rejected,
        "fx_rate": fx_rate,
        "fx_source": fx_info["source"],
        "updated_est_rmb": updated_est_rmb,
        "items": imported_rows[:20],
    }


# ---------------------------------------------------------------- 估值管线
def _confidence_of(n, source):
    if source == "sku_bucket":
        return "high" if n >= MIN_BUCKET_N else "medium"
    if source in ("matrix_infer", "manual_anchor"):
        return "low"
    return "medium"


def _active_noise_words(conn):
    try:
        return tuple(str(r[0]) for r in conn.execute(
            "SELECT word FROM noise_blacklist WHERE active=1") if r and r[0])
    except sqlite3.Error:
        return ()


def _merge_archived_sales(conn, card, raw_sales, keyword=""):
    """打通本地永久历史库 market_sales 与当次实时抓取 raw_sales（幂等去重合并）。

    解决痛点：此前外挂只看当次实时 raw_sales，一旦卡淘翻页截断或清理历史成交，
    本地 market_sales 沉淀的同款历史成交完全没参与六维分桶计算。
    """
    merged = []
    seen_ids = set()
    seen_sigs = set()

    def _push(item_id, title, price, sold_date, bid_count=None, url=""):
        try:
            p = float(price or 0)
        except (TypeError, ValueError):
            return
        if p <= 0 or not str(title or "").strip():
            return
        iid = str(item_id or "").strip()
        d_str = str(sold_date or "").strip()[:19]
        sig = (str(title).strip().lower(), d_str[:10], round(p, 2))
        if iid and iid in seen_ids:
            return
        if sig in seen_sigs:
            return
        if iid:
            seen_ids.add(iid)
        seen_sigs.add(sig)
        merged.append({
            "id": iid,
            "item_id": iid,
            "title": str(title).strip(),
            "price": p,
            "sold_date": d_str,
            "bid_count": bid_count,
            "url": str(url or ""),
        })

    for s in (raw_sales or []):
        _push(s.get("id") or s.get("item_id"), s.get("title"), s.get("price"),
              s.get("sold_date") or s.get("end_time") or s.get("closed_str"),
              s.get("bid_count"), s.get("url"))

    cid = str(_get(card, "card_id") or "").strip()
    player_full = str(_get(card, "player") or "").strip()
    cn_plain = re.sub(r"[（(][^）)]*[）)]", "", player_full).strip()
    clauses, params = [], []
    if cid:
        clauses.append("card_id = ?")
        params.append(cid)
    if player_full:
        clauses.append("player_hint = ?")
        params.append(player_full)
    if cn_plain and len(cn_plain) >= 2:
        clauses.append("player_hint LIKE ?")
        params.append("%%%s%%" % cn_plain)
    if keyword and len(str(keyword).strip()) >= 2:
        clauses.append("keyword = ?")
        params.append(str(keyword).strip())

    if clauses:
        try:
            sql = ("SELECT item_id, title, price, sold_date, bid_count, url FROM market_sales "
                   "WHERE price > 0 AND (%s) "
                   "ORDER BY CASE WHEN card_id = ? THEN 0 ELSE 1 END, sold_date DESC, id DESC LIMIT 600"
                   % " OR ".join(clauses))
            for r in conn.execute(sql, params + [cid]).fetchall():
                _push(_get(r, "item_id"), _get(r, "title"), _get(r, "price"),
                      _get(r, "sold_date"), _get(r, "bid_count"), _get(r, "url"))
        except sqlite3.Error as exc:
            logger.debug("读取本地 market_sales 归档跳过：%s", exc)

    return merged


def process_samples(conn, card, raw_sales, case_tokens):
    """模块一主流程：六维严格同桶过滤 → 自适应两段式 IQR 去极值 → 90天时间加权中位数。"""
    noise_words = _active_noise_words(conn)
    rejects = []
    rejected_titles = []   # 存原始标题，供周更黑名单提炼噪音词
    kept = []
    for s in raw_sales or []:
        ok, reason = anchor_check(card, s, case_tokens, noise_words=noise_words)
        if not ok:
            rejects.append(reason)
            rejected_titles.append((reason, str(s.get("title") or "")[:80]))
            continue
        price = float(s.get("price") or 0)
        if price <= 0:
            continue
        kept.append(s)

    # 每个原因记录最多 3 条真实标题：只存"被剔除 N 条"这种汇总，
    # 周更黑名单就永远提炼不出噪音词（上一版就是这样，noise_blacklist 一直是 0）。
    cid_str = str(_get(card, "card_id") or "")
    per_reason = {}
    for reason, title in rejected_titles:
        lst = per_reason.setdefault(reason, [])
        if title and title not in lst and len(lst) < 3:
            lst.append(title)
    for reason, titles in per_reason.items():
        try:
            for title in titles:
                conn.execute(
                    "INSERT INTO anchor_reject_log (card_id, title, reason) VALUES (?,?,?)",
                    (cid_str, title, reason))
            if not titles:
                conn.execute(
                    "INSERT INTO anchor_reject_log (card_id, title, reason) VALUES (?,?,?)",
                    (cid_str, "%d 条（无标题）" % rejects.count(reason), reason))
        except sqlite3.Error:
            pass

    prices = [float(s.get("price") or 0) for s in kept]
    if prices:
        lo, hi, _ = iqr_bounds(prices)
        kept = [s for s in kept if lo <= float(s.get("price") or 0) <= hi]

    # 展示样本按成交日期倒序排列，便于详情页优先查看最新成交证据
    kept.sort(key=lambda s: str(s.get("sold_date") or ""), reverse=True)

    pairs = [(float(s.get("price") or 0), age_weight(_sale_age_days(s.get("sold_date"))))
             for s in kept]
    n = len(pairs)
    if n >= MIN_BUCKET_N:
        return {"value": round(weighted_median(pairs), 2), "sample": n,
                "source": "sku_bucket", "confidence": "high",
                "note": "同款实盘加权中位数（30/90/更早 = 1.0/0.6/0.3，n=%d）" % n,
                "samples": kept, "rejects": len(rejects)}

    infer = matrix_infer(conn, card)
    if infer and infer["value"] > 0:
        return {"value": infer["value"], "sample": n, "source": "matrix_infer",
                "confidence": "low",
                "note": "同桶样本 %d <3，按同系列阶梯推演（参照 %s ¥%.0f × %.2f）"
                        % (n, infer["ref_bucket"], infer["ref_value"], infer["multiplier"]),
                "samples": kept, "rejects": len(rejects)}
    return None


def wrap_refresh_card_value(ctx, orig, ns):
    """替换估值出口：归档并打通本地历史池 + 六维过滤重算 + 施加锁定保护。

    返回结构保持与 main.py 原函数一致（value/sample/source/confidence/note/samples…），
    这样 revalue_card 不需要改一行。
    """
    def _refresh_card_value(conn, card_id, player_hint, keyword, raw_sales, tokens,
                            parallel="", card_type="", notes="", year_set="", serial="",
                            grader="", grade_score=0, is_auto=None):
        td = orig(conn, card_id, player_hint, keyword, raw_sales, tokens,
                  parallel=parallel, card_type=card_type, notes=notes, year_set=year_set,
                  serial=serial, grader=grader, grade_score=grade_score, is_auto=is_auto)
        try:
            row = conn.execute("SELECT * FROM cards WHERE card_id=?", (card_id,)).fetchone()
            if row is None:
                return td
            # 合并运行时覆写参数与数据库字段，防止外层刚推断的 parallel/grader 未落库时漏读
            card_ctx = dict(row)
            if parallel and not str(card_ctx.get("parallel") or "").strip():
                card_ctx["parallel"] = parallel
            if grader and not str(card_ctx.get("grader") or "").strip():
                card_ctx["grader"] = grader
            if grade_score and not float(card_ctx.get("grade_score") or 0):
                card_ctx["grade_score"] = grade_score
            if is_auto is not None and card_ctx.get("is_auto") is None:
                card_ctx["is_auto"] = 1 if is_auto else 0

            merged_pool = _merge_archived_sales(conn, card_ctx, raw_sales, keyword=keyword)
            if not merged_pool:
                return {**td, "value": 0, "sample": 0, "earliest": "",
                        "source": "insufficient_bucket", "confidence": "low",
                        "note": "严格同桶有效样本 <3 且本地无同款归档，保留人工锚定估值",
                        "samples": []}

            case_tokens = _case_tokens(conn)
            result = process_samples(conn, card_ctx, merged_pool, case_tokens)
            if not result:
                # 铁律：同桶样本 <3 且无法推演 → **保留人工锚点**。
                # 绝不能把 main.py 旧口径的「单条最近成交」放回去——那正是
                # 贾巴尔 ¥5500 被一条 ¥29、弗拉格 ¥1050 被一条 ¥25 覆盖的原因。
                logger.info("[同桶不足] %s 无可用同款样本，保留人工锚定估值", card_id)
                return {**td, "value": 0, "sample": 0, "earliest": "",
                        "source": "insufficient_bucket", "confidence": "low",
                        "note": "严格同桶有效样本 <3 且无法推演，保留人工锚定估值",
                        "samples": []}

            est = float(_get(row, "est_raw_price") or 0)
            verified = int(_get(row, "is_verified") or 0) == 1
            floor = float(_get(row, "price_lock_floor") or 0)
            value = float(result["value"])

            # 保护下限：已核验 + 有下限 + 新估值低于下限 → 不覆盖
            if verified and floor > 0 and value < floor:
                logger.info("[锁定保护] %s 新估值 ¥%.0f < 保护下限 ¥%.0f → 不覆盖",
                            card_id, value, floor)
                return {**td, "value": 0, "sample": result["sample"],
                        "source": "lock_floor_blocked", "confidence": "low",
                        "note": "自动估值 ¥%.0f 低于人工保护下限 ¥%.0f，已拦截" % (value, floor),
                        "samples": result.get("samples", [])[:20]}

            # 低置信度保护：样本<2 且波动 >±40% → 不覆盖
            if result["sample"] < 2 and est > 0 and abs(value - est) / est > LOW_CONF_SWING:
                logger.info("[低置信度] %s 样本 %d，波动 %.0f%% → 标低置信度不覆盖",
                            card_id, result["sample"], abs(value - est) / est * 100)
                try:
                    conn.execute("UPDATE cards SET low_confidence=1, valuation_status='low_confidence',"
                                 " valuation_note=? WHERE card_id=?",
                                 (result["note"], card_id))
                    conn.commit()
                except sqlite3.Error:
                    pass
                return {**td, "value": 0, "sample": result["sample"],
                        "source": "low_confidence", "confidence": "low",
                        "note": result["note"], "samples": result.get("samples", [])[:20]}

            samples_out = [{"title": s.get("title") or "",
                            "price": float(s.get("price") or 0),
                            "closed_str": str(s.get("sold_date") or "")[:10]}
                           for s in (result.get("samples") or [])[:20]]
            latest_dt = samples_out[0]["closed_str"] if samples_out else ""
            earliest_dt = samples_out[-1]["closed_str"] if samples_out else ""
            return {**td,
                    "value": value,
                    "sample": result["sample"],
                    "exact_count": result["sample"],
                    "latest_sale_date": latest_dt,
                    "earliest": earliest_dt,
                    "source": result["source"],
                    "confidence": result["confidence"],
                    "note": result["note"],
                    "samples": samples_out}
        except Exception as exc:
            logger.warning("定价引擎异常，回退原逻辑：%s", exc)
            return td

    _refresh_card_value._pricing_v1 = True
    return _refresh_card_value


def _case_tokens(conn):
    try:
        return [str(r[0]).lower() for r in conn.execute(
            "SELECT token FROM case_hit_tokens WHERE weight > 0")]
    except sqlite3.Error:
        return ["all kings", "solus", "alter ego", "moment in time", "white sparkle"]


# ---------------------------------------------------------------- 导出 + 安装
def ingest_radar_closed_fills(conn):
    """增量吸入捡漏雷达每晚盯盘收割的真实终局成交（/app/data/radar/closed_fills.jsonl），
    经八维身份锁 anchor_check 校验后自动绑定到在库同款卡片，实现『雷达夜夜盯盘 → Vault 自动长样本』！
    """
    radar_fills = "/app/data/radar/closed_fills.jsonl"
    if not os.path.exists(radar_fills):
        radar_fills = "/volume2/docker/cardhobby_radar/data/closed_fills.jsonl"
    if not os.path.exists(radar_fills):
        return {"ingested": 0, "matched_cards": 0}

    existing_iids = {
        str(r[0]) for r in conn.execute("SELECT item_id FROM market_sales WHERE item_id IS NOT NULL AND item_id != ''").fetchall()
    }
    cards = [dict(r) for r in conn.execute("SELECT * FROM cards").fetchall()]
    case_tokens = _case_tokens(conn)
    noise_words = _active_noise_words(conn)
    now_str = time.strftime("%Y-%m-%d %H:%M:%S")
    ingested = 0
    matched_cards = 0

    try:
        with open(radar_fills, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                iid = str(d.get("item_id") or "").strip()
                if not iid or iid in existing_iids or d.get("is_unsold"):
                    continue
                price = float(d.get("final_price") or 0)
                bids = int(d.get("bid_count_final") or 0)
                if price <= 0 or (price <= 1.0 and bids == 0):
                    continue
                title = str(d.get("title") or "").strip()
                if not title:
                    continue
                ts = d.get("deadline_ts") or d.get("closed_at")
                sold_dt = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts))) if ts else now_str
                url = "https://www.cardhobby.com.cn/market/item/%s" % iid

                matched_cid = ""
                matched_player = str(d.get("player_cn") or "")
                sale_obj = {"title": title, "price": price, "bid_count": bids, "sold_date": sold_dt}
                p_en_last = str(d.get("player_en") or "").split()[-1].lower() if d.get("player_en") else ""
                t_low = title.lower()
                for c in cards:
                    cp = str(c.get("player") or "")
                    if (matched_player and matched_player in cp) or (p_en_last and len(p_en_last) >= 4 and p_en_last in t_low):
                        ok, _ = anchor_check(c, sale_obj, case_tokens, noise_words=noise_words)
                        if ok:
                            matched_cid = c["card_id"]
                            matched_player = cp
                            matched_cards += 1
                            break

                conn.execute(
                    """INSERT OR IGNORE INTO market_sales (
                        item_id, keyword, title, price, sold_date, bid_count, url,
                        player_hint, card_id, source, archived_at, first_seen_at,
                        anchor_ok, match_state, match_score
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        iid, str(d.get("player_cn") or ""), title, price, sold_dt, bids, url,
                        matched_player, matched_cid, "radar_closed_fill", now_str, now_str,
                        (1 if matched_cid else None), ("same" if matched_cid else ""), (10 if matched_cid else 0)
                    )
                )
                existing_iids.add(iid)
                ingested += 1
        conn.commit()
    except Exception as exc:
        logger.warning("吸入雷达 closed_fills 异常：%s", exc)
    return {"ingested": ingested, "matched_cards": matched_cards}


def export_clean_sales_for_radar(conn, folder):
    """把 Card Vault 净化的同款真值成交（附带 tier_key + player_cn）导出为 radar_ctl/vault_sales_export.jsonl，
    供雷达 market_base 直接以 L1/L2 定锚！
    """
    if not folder:
        return 0
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "vault_sales_export.jsonl")
    tmp = "%s.tmp-%d" % (path, os.getpid())
    cards_map = {r["card_id"]: dict(r) for r in conn.execute("SELECT card_id, player, tier_key, serial, is_auto, card_type FROM cards").fetchall()}
    rows = conn.execute(
        "SELECT item_id, card_id, player_hint, title, price, sold_date, bid_count, url FROM market_sales WHERE anchor_ok = 1 AND price > 0"
    ).fetchall()
    cnt = 0
    with open(tmp, "w", encoding="utf-8") as wf:
        for r in rows:
            d = dict(r)
            c = cards_map.get(d.get("card_id") or "")
            ph = str((c or {}).get("player") or d.get("player_hint") or "").strip()
            if "cristiano ronaldo" in ph.lower():
                p_cn = "C罗"
            elif "giannis" in ph.lower():
                p_cn = "字母哥"
            else:
                cn_raw = re.sub(r"[（(][^）)]*[）)]", "", ph).split("/")[0].strip()
                parts = [p.strip() for p in re.split(r"[·•・\-－—\s]+", cn_raw) if p.strip()]
                p_cn = parts[-1] if parts else cn_raw
            tk = str((c or {}).get("tier_key") or "").strip()
            if not tk and c:
                den = _denom_of(c)
                want_a = _card_wants_auto(c)
                if want_a:
                    tk = "base_auto" if den is None else ("s_" + _denom_bucket(den) if _denom_bucket(den) != "over_399" else "base_auto")
                elif den is not None and _denom_bucket(den) != "over_399":
                    tk = "p_" + _denom_bucket(den)
            d["player_cn"] = p_cn
            d["tier_key"] = tk
            wf.write(json.dumps(d, ensure_ascii=False) + "\n")
            cnt += 1
    os.replace(tmp, path)
    return cnt


def export_for_radar(ctx):
    """把特卡词表、噪音黑名单与净化成交库双向同步给雷达（它读不到 DB）。"""
    out = {}
    conn = ctx.conn()
    folder = getattr(ctx, "radar_ctl", None)
    try:
        out["radar_ingested"] = ingest_radar_closed_fills(conn)
        tokens = [{"token": r[0], "weight": r[1], "is_ssp": r[2]}
                  for r in conn.execute("SELECT token, weight, is_ssp FROM case_hit_tokens")]
        noise = [r[0] for r in conn.execute("SELECT word FROM noise_blacklist WHERE active=1")]
        if folder:
            out["vault_sales_exported"] = export_clean_sales_for_radar(conn, folder)
    except sqlite3.Error:
        tokens, noise = [], []
    finally:
        conn.close()
    folder = getattr(ctx, "radar_ctl", None)
    if not folder:
        return {}
    os.makedirs(folder, exist_ok=True)
    for name, payload in (("case_hit_tokens.json", {"tokens": tokens}),
                          ("noise_blacklist.json", {"words": noise})):
        path = os.path.join(folder, name)
        tmp = "%s.tmp-%d" % (path, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        out[name] = len(tokens) if "case_hit" in name else len(noise)
    return out


SOURCE_LABELS = (
    ("同款实盘加权中位数", "实盘中位数"),
    ("阶梯推演", "阶梯推演"),
    ("保留人工锚定", "人工锚定"),
    ("保护下限", "锁定保护"),
    ("最近同款成交", "最近同款"),
)


def source_label(note, status=""):
    note = note or ""
    for key, label in SOURCE_LABELS:
        if key in note:
            return label
    if status == "insufficient":
        return "样本不足"
    if status == "low_confidence":
        return "低置信度"
    return "—"


def _state_get(conn, key):
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS maintenance_state ("
                     "key TEXT PRIMARY KEY, value TEXT DEFAULT '', updated_at TEXT DEFAULT '')")
        row = conn.execute("SELECT value FROM maintenance_state WHERE key=?", (key,)).fetchone()
        return row[0] if row else ""
    except sqlite3.Error:
        return ""


def _state_set(conn, key, value):
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS maintenance_state ("
                     "key TEXT PRIMARY KEY, value TEXT DEFAULT '', updated_at TEXT DEFAULT '')")
        conn.execute("INSERT INTO maintenance_state (key, value, updated_at) VALUES (?,?,?)"
                     " ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
                     " updated_at=excluded.updated_at",
                     (key, str(value), time.strftime("%Y-%m-%d %H:%M:%S")))
        conn.commit()
    except sqlite3.Error:
        pass


def run_weekly(ctx, force=False):
    """周更：自动绑定 → 学矩阵 → 聚合黑名单。应用内自调度用。"""
    conn = ctx.conn()
    try:
        last = _state_get(conn, "last_weekly_run")
        if last and not force:
            try:
                age = (time.time() - time.mktime(time.strptime(last, "%Y-%m-%d %H:%M:%S"))) / 86400
                if age < 7:
                    return {"skipped": True, "last": last, "age_days": round(age, 1)}
            except (ValueError, OverflowError):
                pass
        bind = bind_sales_card_ids(conn)
        mat = learn_matrix(conn)
        noise = aggregate_noise(conn)
        radar_in = ingest_radar_closed_fills(conn)
        radar_out = export_clean_sales_for_radar(conn, getattr(ctx, "radar_ctl", None))
        _state_set(conn, "last_weekly_run", time.strftime("%Y-%m-%d %H:%M:%S"))
        out = {"skipped": False, "bind": bind, "matrix": mat, "noise": noise, "radar_in": radar_in, "radar_out": radar_out}
        logger.info("周更完成：%s", out)
        return out
    finally:
        conn.close()


def start_weekly_scheduler(ctx, interval_sec=1800):
    """轻量自调度：每 30 分钟醒一次，距上次 >7 天就跑周更。

    不依赖 APScheduler，也不需要在群晖里配 cron；DSM 任务计划仍可用作双保险。
    """
    import threading

    def loop():
        while True:
            try:
                run_weekly(ctx)
            except Exception as exc:
                logger.warning("周更调度异常（下次再试）：%s", exc)
            time.sleep(interval_sec)

    t = threading.Thread(target=loop, name="pricing-weekly", daemon=True)
    t.start()
    return {"started": True, "interval_sec": interval_sec}


def install(ns, ctx, fastapi=None):
    """挂载到 main.py 命名空间。幂等，不抛异常。"""
    report = {"version": "v1", "steps": {}}
    try:
        orig = ns.get("_refresh_card_value")
        if orig is None:
            report["steps"]["refresh"] = "missing"
        elif getattr(orig, "_pricing_v1", False):
            report["steps"]["refresh"] = "already"
        else:
            ns["_refresh_card_value"] = wrap_refresh_card_value(ctx, orig, ns)
            report["steps"]["refresh"] = "installed"

        app = ns.get("app")
        if app is not None:
            existing = {getattr(r, "path", "") for r in app.routes}
            if "/api/cards/{card_id}/verify" in existing:
                report["steps"]["routes"] = "already"
            else:
                if fastapi is None:
                    import fastapi as fastapi  # noqa: F811
                app.include_router(build_router(ctx, fastapi))
                report["steps"]["routes"] = "installed"

        report["steps"]["export"] = export_for_radar(ctx)
        if os.getenv("PRICING_WEEKLY_SCHEDULER", "1") != "0":
            try:
                report["steps"]["weekly_scheduler"] = start_weekly_scheduler(ctx)
            except Exception as exc:
                report["steps"]["weekly_scheduler"] = {"error": str(exc)}
        report["status"] = "ok"
        logger.info("定价引擎 v1 已挂载：%s", report["steps"])
        return report
    except Exception as exc:
        logger.warning("定价引擎 v1 挂载失败（回退原有逻辑）：%s", exc)
        report["status"] = "error"
        report["error"] = str(exc)
        return report
