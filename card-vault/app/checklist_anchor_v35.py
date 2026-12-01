# -*- coding: utf-8 -*-
"""Checklist 真值锚定 v3.5 —— Card Vault 生产环境的**外挂模块**。

为什么要做成外挂模块而不是直接改 main.py
----------------------------------------
线上 main.py 有 6300+ 行，直接改十几处函数，任何一处 anchor 对不上就是线上 500，
而且回滚要靠 diff 还原。做成外挂模块后：

    main.py 末尾只多 6 行  →  import 本模块 + 调 attach(globals())
    全部逻辑在本文件      →  出问题删掉本文件、还原 main.py 那 6 行即可

attach() 做四件事：
  1. 补齐 checklists 建表 / 两列标准词 / 索引，cards 补 tier_key（幂等 ALTER）
  2. 给 checklists 真值表加三个接口：seed-json（幂等入库）/ lookup（查锚点）/ tier 回写
  3. 包一层 build_search_query：命中真值表就用人工校准词，否则走原正则
  4. 包一层 revalue_card：重估前先用真值表把 search_query / parallel 补准
  5. 把真值快照导出给雷达容器（单向文件交换，与 vault_inventory 同套路）

铁律：任何一步失败都只打印告警，绝不让服务起不来。
"""
import json
import logging
import os
import re
import sqlite3
import time
import unicodedata

logger = logging.getLogger("checklist_anchor_v35")

MARK_VERSION = "v35"

# checklists 表的后加列（老库增量补，绝不重建表）
CHECKLIST_COLUMNS_EXTRA = {
    "canonical_query_cn": "TEXT DEFAULT ''",
    "canonical_query_en": "TEXT DEFAULT ''",
}

# 雷达与 market_base 在用的档位键（p_250_399 雷达在用，market_base 暂未收录）
TIER_KEYS = {
    "p_1_10", "s_1_10", "p_15_25", "s_15_25", "p_35_50", "s_35_50",
    "p_75_99", "s_75_99", "p_125_199", "s_125_199", "p_250_399", "s_250_399",
    "base_auto", "case_hit",
    # 2026-11 用户核对后引入的两个语义档位：无编平行 / 纯 base
    "base", "parallel_unnumbered",
}

CHECKLIST_DDL = """
    CREATE TABLE IF NOT EXISTS checklists (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sport TEXT,
        year TEXT,
        brand TEXT,
        series TEXT,
        card_number TEXT,
        player_en TEXT,
        player_cn TEXT,
        team TEXT,
        subset TEXT,
        is_rookie INTEGER DEFAULT 0,
        is_auto INTEGER DEFAULT 0,
        is_relic INTEGER DEFAULT 0,
        serial_max INTEGER,
        parallels TEXT,
        source TEXT,
        notes TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
"""

SEED_COLUMNS = (
    "sport", "year", "brand", "series", "card_number", "player_en", "player_cn",
    "team", "subset", "is_rookie", "is_auto", "is_relic", "serial_max",
    "parallels", "source", "notes", "canonical_query_cn", "canonical_query_en",
)

_DENOM_RE = re.compile(r"/\s*(\d{1,5})")
_NORM_RE = re.compile(r"[\s\-_·•・.,，、/|()（）\[\]【】]+")


# ---------------------------------------------------------------- 基础设施
class Ctx:
    """把 main.py 里的连接方式 / 路径 / app 收集起来，避免到处传参。"""

    def __init__(self, ns):
        self.ns = ns
        self.db_path = ns.get("DB_PATH") or ""
        self.data_dir = ns.get("DATA_DIR") or os.path.dirname(self.db_path)
        self.radar_ctl = ns.get("RADAR_CTL_DIR") or os.path.join(self.data_dir, "radar_ctl")
        self.truth_path = os.path.join(self.radar_ctl, "checklists_truth.json")
        self.vault_inventory = ns.get("VAULT_INVENTORY") or os.path.join(
            self.radar_ctl, "vault_inventory.json")

    def conn(self):
        conn = sqlite3.connect(self.db_path, timeout=5)
        conn.row_factory = sqlite3.Row
        return conn


def _get(row, key, default=""):
    if row is None:
        return default
    try:
        keys = row.keys()
    except AttributeError:
        return row.get(key, default) if isinstance(row, dict) else default
    return row[key] if key in keys else default


def _norm(text):
    """归一化：折叠变音符（Dončić→Doncic）+ 去分隔符 + 小写。

    cards.player 里存的是 `卢卡·东契奇 (Luka Dončić)` 这种带变音符的写法，
    checklists.player_en 是 `Luka Doncic`——不做 Unicode 折叠永远对不上。
    """
    s = unicodedata.normalize("NFKD", str(text or ""))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return _NORM_RE.sub("", s).lower()


def _player_aliases(player):
    """把 `中文名 (English Name)` 拆成一堆可比对的写法。

    cards.player 的实际存量写法：
        卢卡·东契奇 (Luka Dončić)
        托尼·克罗斯 (Toni Kroos)
        Giulio Zeppieri          ← 只有英文
    而 checklists 是 player_cn / player_en 分列。所以要同时产出：
        整串 / 括号外中文 / 中文姓氏 / 括号内英文 / 英文姓氏
    任何一条能命中就算球员对上。
    """
    text = str(player or "").strip()
    if not text:
        return []
    out = []

    def push(value, minlen=2):
        key = _norm(value)
        if len(key) >= minlen and key not in out:
            out.append(key)

    m = re.search(r"[（(]([^）)]+)[）)]", text)
    chinese = re.sub(r"[（(][^）)]*[）)]", "", text).strip() or text
    english = m.group(1).strip() if m else ""

    push(chinese)
    for sep in ("·", "•", "・"):
        if sep in chinese:
            push(chinese.split(sep)[-1])
    if english:
        push(english, 3)
        parts = english.split()
        if len(parts) > 1:
            push(parts[-1], 4)
    push(text, 3)
    return out


def _serial_token(serial):
    """编数分母：返回 '1/1' / '/99' / ''（四位数年份不算限量）。"""
    m = _DENOM_RE.search(str(serial or ""))
    if not m:
        return ""
    try:
        den = int(m.group(1))
    except (TypeError, ValueError):
        return ""
    if den <= 1:
        return "1/1"
    if 1900 <= den <= 2099:
        return ""
    return "/%d" % den


# ---------------------------------------------------------------- 1. 建表
def ensure_schema(ctx):
    """补齐 checklists 表/列/索引与 cards.tier_key。幂等，失败只告警。"""
    report = {}
    conn = ctx.conn()
    try:
        cur = conn.cursor()
        cur.execute(CHECKLIST_DDL)
        cur.execute("PRAGMA table_info(checklists)")
        have = {row[1] for row in cur.fetchall()}
        added = []
        for col, decl in CHECKLIST_COLUMNS_EXTRA.items():
            if col not in have:
                cur.execute("ALTER TABLE checklists ADD COLUMN %s %s" % (col, decl))
                added.append(col)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_checklist_search "
                    "ON checklists(series, player_en, player_cn, card_number)")
        # 非唯一索引：线上老数据存在 series+card_number+player_en 重复行，
        # 建 UNIQUE 会让服务直接起不来。幂等去重在 seed-json 里做。
        cur.execute("CREATE INDEX IF NOT EXISTS idx_checklist_anchor "
                    "ON checklists(series, card_number, player_en)")

        # cards.tier_key（老库没有就补）
        cur.execute("PRAGMA table_info(cards)")
        card_cols = {row[1] for row in cur.fetchall()}
        if "tier_key" not in card_cols:
            cur.execute("ALTER TABLE cards ADD COLUMN tier_key TEXT DEFAULT ''")
            report["cards_tier_key_added"] = True

        # market_sales 海外双币种扩展字段（130point / eBay 原始美元、实时汇率与成交方式）
        cur.execute("PRAGMA table_info(market_sales)")
        ms_cols = {row[1] for row in cur.fetchall()}
        ms_added = []
        for mcol, mdecl in (
            ("currency", "TEXT DEFAULT 'CNY'"),
            ("orig_price", "REAL DEFAULT 0"),
            ("fx_rate", "REAL DEFAULT 1.0"),
            ("sale_type", "TEXT DEFAULT ''"),
        ):
            if mcol not in ms_cols:
                cur.execute("ALTER TABLE market_sales ADD COLUMN %s %s" % (mcol, mdecl))
                ms_added.append(mcol)
        if ms_added:
            report["market_sales_columns_added"] = ms_added

        conn.commit()
        report["checklist_columns_added"] = added
    finally:
        conn.close()
    return report


# ---------------------------------------------------------------- 2. 真值查询
def _player_sql_terms(player):
    """给 SQL 预筛用的**原文**片段（不能折变音符，LIKE 要对着库里的原值打）。

    `卢卡·东契奇 (Luka Dončić)` → ['卢卡·东契奇', '东契奇', 'Luka Dončić', 'Dončić']
    """
    text = str(player or "").strip()
    if not text:
        return []
    terms = []

    def push(value):
        v = str(value or "").strip()
        if len(v) >= 2 and v not in terms:
            terms.append(v)

    m = re.search(r"[（(]([^）)]+)[）)]", text)
    chinese = re.sub(r"[（(][^）)]*[）)]", "", text).strip() or text
    english = m.group(1).strip() if m else ""
    push(chinese)
    for sep in ("·", "•", "・"):
        if sep in chinese:
            push(chinese.split(sep)[-1])
    if english:
        push(english)
        parts = english.split()
        if len(parts) > 1:
            push(parts[-1])
    return terms


def lookup_anchor(ctx, player="", card_number="", series=""):
    """在 checklists 里找这张卡的锚点。打分 + **球员硬否决**，规则同本地实现。"""
    player = (player or "").strip()
    card_number = str(card_number or "").strip()
    series = (series or "").strip()
    if not player and not card_number:
        return None

    conn = ctx.conn()
    try:
        # 预筛要同时兜住「中英合体写法」：用原文片段分别 LIKE，而不是拿整串去匹配
        terms = _player_sql_terms(player)
        clauses, params = [], []
        if card_number:
            clauses.append("TRIM(card_number) = ?")
            params.append(card_number)
        for term in terms:
            clauses.append("(LOWER(player_en) LIKE LOWER(?) OR LOWER(player_cn) LIKE LOWER(?))")
            params.extend(["%%%s%%" % term, "%%%s%%" % term])
        if series:
            # 必须先排除空系列行：否则 `LOWER(?) LIKE '%' || '' || '%'` = LIKE '%%'
            # 会把 463 条无系列行全部命中，60 行配额被吃光，真正的行反而被 LIMIT 截断。
            clauses.append("(TRIM(COALESCE(series,'')) <> '' AND "
                           "(LOWER(series) LIKE LOWER(?) OR LOWER(?) LIKE '%' || LOWER(series) || '%'))")
            params.extend(["%%%s%%" % series, "%%%s%%" % series])
        if not clauses:
            return None
        rows = conn.execute(
            "SELECT * FROM checklists WHERE " + " OR ".join(clauses) +
            " ORDER BY CASE WHEN TRIM(card_number) = ? THEN 0 ELSE 1 END, id DESC "
            "LIMIT 3000", params + [card_number]).fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        conn.close()

    aliases = _player_aliases(player)
    ys_norm = _norm(series)

    best, best_score = None, 0
    for row in rows or []:
        row_num = str(_get(row, "card_number") or "").strip()
        num_hit = bool(card_number and row_num == card_number)

        row_player_norm = _norm("%s %s" % (_get(row, "player_en"), _get(row, "player_cn")))
        player_hit = bool(aliases) and any(a in row_player_norm for a in aliases)

        # 硬否决：给了球员、行里也有球员名，就是比不上 → 整行作废
        if player and row_player_norm and not player_hit:
            continue

        score = (3 if num_hit else 0) + (2 if player_hit else 0)
        row_series = _norm(_get(row, "series"))
        if ys_norm and row_series and (row_series in ys_norm or ys_norm in row_series):
            score += 1
        if score > best_score:
            best, best_score = row, score
    return best if best_score >= 2 else None


def canonical_query(row, lang="cn"):
    """优先人工校准的 canonical_query_*，没有就按结构化列拼（不解析自由文本）。"""
    if row is None:
        return ""
    key = "canonical_query_en" if lang == "en" else "canonical_query_cn"
    exact = str(_get(row, key) or "").strip()
    if exact:
        return exact
    if lang == "en":
        parts = [_get(row, "year"), _get(row, "series"), _get(row, "player_en"),
                 _get(row, "card_number")]
    else:
        parts = [_get(row, "year"), _get(row, "series"),
                 _get(row, "player_cn") or _get(row, "player_en"), _get(row, "card_number")]
    return " ".join(str(p).strip() for p in parts if p and str(p).strip())


def parallel_hint(row, serial=""):
    """按编数在平行阶梯里对号入座；撞多条返回空（不猜）。"""
    raw = _get(row, "parallels")
    if not raw:
        return ""
    try:
        items = json.loads(raw) if isinstance(raw, str) else list(raw)
    except (ValueError, TypeError):
        return ""
    token = _serial_token(serial)
    if not token or not items:
        return ""
    hits = [str(x) for x in items if token in str(x)]
    if len(hits) != 1:
        return ""
    label = hits[0]
    m = re.search(r"[（(]([^）)]+)[）)]", label)
    return (m.group(1) if m else label).strip()


# ---------------------------------------------------------------- 3. 真值快照
def export_truth(ctx):
    """把 checklists 导出给雷达（单向文件交换，和 vault_inventory 同套路）。"""
    conn = ctx.conn()
    try:
        try:
            rows = conn.execute(
                "SELECT player_en, player_cn, card_number, series, year, brand, sport,"
                " subset, is_auto, is_rookie, serial_max, parallels, canonical_query_cn,"
                " canonical_query_en FROM checklists").fetchall()
        except sqlite3.Error:
            rows = []
    finally:
        conn.close()

    items = []
    for row in rows:
        item = dict(row)
        item["parallels"] = item.get("parallels") or "[]"
        item["canonical_query_cn"] = item.get("canonical_query_cn") or ""
        item["canonical_query_en"] = item.get("canonical_query_en") or ""
        items.append(item)

    payload = {"exported_ts": int(time.time()), "count": len(items), "items": items}
    os.makedirs(os.path.dirname(ctx.truth_path), exist_ok=True)
    tmp = "%s.tmp-%d" % (ctx.truth_path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, ctx.truth_path)
    return len(items)


# ---------------------------------------------------------------- 4. 接口
def build_router(ctx, fastapi):
    """构造 /api/checklists/seed-json、/lookup 与 /api/cards/{id}/tier 三个接口。"""
    APIRouter = fastapi.APIRouter
    Form = fastapi.Form
    Request = fastapi.Request
    HTTPException = fastapi.HTTPException
    router = APIRouter()

    @router.post("/api/checklists/seed-json")
    async def seed_checklists_json(request: Request):
        """粘贴 JSON 批量入库真值表，按 series+card_number+player_en 幂等去重。"""
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="请求体必须是合法 JSON")
        if isinstance(body, list):
            items = body
        elif isinstance(body, dict):
            items = body.get("items")
            if items is None:
                items = body.get("cards")
            if isinstance(items, dict):
                items = [items]
        else:
            items = None
        if not isinstance(items, list):
            raise HTTPException(status_code=400, detail="items 必须是数组")

        conn = ctx.conn()
        inserted = skipped = updated = 0
        try:
            for it in items:
                if not isinstance(it, dict):
                    skipped += 1
                    continue
                series = str(it.get("series") or "").strip()
                card_number = str(it.get("card_number") or "").strip()
                player_en = str(it.get("player_en") or "").strip()
                player_cn = str(it.get("player_cn") or "").strip()
                if not series or not (card_number or player_en or player_cn):
                    skipped += 1
                    continue

                parallels = it.get("parallels")
                if parallels is None:
                    parallels_json = "[]"
                elif isinstance(parallels, str):
                    parallels_json = parallels
                else:
                    parallels_json = json.dumps(parallels, ensure_ascii=False)

                exists = conn.execute(
                    "SELECT id FROM checklists WHERE series = ? AND card_number = ? AND player_en = ?",
                    (series, card_number, player_en)).fetchone()
                if exists is None:
                    conn.execute(
                        "INSERT INTO checklists (%s) VALUES (%s)"
                        % (", ".join(SEED_COLUMNS), ", ".join("?" * len(SEED_COLUMNS))),
                        (
                            str(it.get("sport") or "").strip(),
                            str(it.get("year") or "").strip(),
                            str(it.get("brand") or "").strip(),
                            series, card_number, player_en, player_cn,
                            str(it.get("team") or "").strip(),
                            str(it.get("subset") or "Base").strip(),
                            1 if it.get("is_rookie") else 0,
                            1 if it.get("is_auto") else 0,
                            1 if it.get("is_relic") else 0,
                            it.get("serial_max"),
                            parallels_json,
                            str(it.get("source") or "manual_json").strip(),
                            str(it.get("notes") or "").strip(),
                            str(it.get("canonical_query_cn") or "").strip(),
                            str(it.get("canonical_query_en") or "").strip(),
                        ))
                    inserted += 1
                    continue

                q_cn = str(it.get("canonical_query_cn") or "").strip()
                q_en = str(it.get("canonical_query_en") or "").strip()
                if q_cn or q_en:
                    conn.execute(
                        "UPDATE checklists SET "
                        "canonical_query_cn = CASE WHEN ? != '' THEN ? ELSE canonical_query_cn END, "
                        "canonical_query_en = CASE WHEN ? != '' THEN ? ELSE canonical_query_en END "
                        "WHERE id = ?",
                        (q_cn, q_cn, q_en, q_en, exists["id"]))
                    updated += 1
                skipped += 1
            conn.commit()
        finally:
            conn.close()

        if inserted or updated:
            try:
                export_truth(ctx)
            except Exception as exc:
                logger.warning("真值快照导出失败：%s", exc)

        return {"status": "success", "received": len(items),
                "inserted": inserted, "skipped": skipped, "updated": updated}

    @router.get("/api/checklists/lookup")
    def lookup_checklist(player: str = "", card_number: str = "", series: str = ""):
        row = lookup_anchor(ctx, player=player, card_number=card_number, series=series)
        if row is None:
            return {"status": "success", "matched": False, "record": None}
        record = dict(row)
        record["canonical_query_cn"] = canonical_query(row, "cn")
        record["canonical_query_en"] = canonical_query(row, "en")
        return {"status": "success", "matched": True, "record": record}

    @router.post("/api/cards/{card_id}/tier")
    def set_card_tier(card_id: str,
                      tier_key: str = Form(""), tier_desc: str = Form(""),
                      tier_basis: str = Form(""), parallel: str = Form(""),
                      card_number: str = Form(""), is_auto: str = Form("")):
        """窄接口：只更新档位四列（雷达判档后回写用），绝不整行 UPDATE。"""
        key = str(tier_key or "").strip()
        if key and key not in TIER_KEYS:
            raise HTTPException(status_code=400,
                                detail="未知档位键 %r" % key)

        conn = ctx.conn()
        try:
            row = conn.execute("SELECT * FROM cards WHERE card_id = ?", (card_id,)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="卡片不存在")

            sets, params, changed = [], [], []

            # 判断本卡自身客观字段是否含签字特征，防止外部雷达按同名异卡把非签字卡污染成签字卡
            card_obj_text = "%s %s %s" % (
                _get(row, "card_type") or "", _get(row, "parallel") or "", _get(row, "notes") or "")
            card_has_auto_word = bool(
                re.search(r"(?:签字|卡签|亲签|直签|贴纸签|墨迹|签名|\bauto\b|autograph|chromographs|signatures?|scripts?)",
                          card_obj_text, re.I)
                and not re.search(r"(?:无签字|非签字|不带签|non[\s\-]*auto)", card_obj_text, re.I)
            )
            if (key.startswith("s_") or key == "base_auto") and not card_has_auto_word and int(_get(row, "is_auto") or 0) == 0:
                # 非签字卡拒绝被外部写成签字档位，自动纠正为同分母平行档（或跳过）
                key = ("p_" + key[2:]) if (key.startswith("s_") and ("p_" + key[2:]) in TIER_KEYS) else ""

            def consider(col, new_val, only_if_empty=False):
                text = "" if new_val is None else str(new_val).strip()
                if not text:
                    return
                old = "" if _get(row, col) is None else str(_get(row, col)).strip()
                if only_if_empty and old and old.lower() not in ("base", "none", "待查"):
                    return
                if old == text:
                    return
                sets.append("%s = ?" % col)
                params.append(text)
                changed.append(col)

            consider("tier_key", key)
            consider("parallel", parallel, only_if_empty=True)
            consider("card_number", str(card_number or "").strip().lstrip("#"), only_if_empty=True)
            if str(is_auto).strip() != "":
                try:
                    auto_val = 1 if int(str(is_auto).strip()) else 0
                except (TypeError, ValueError):
                    auto_val = None
                # 严禁把本身无签字特征的卡通过 /tier 回写篡改成 is_auto=1
                if auto_val == 1 and not card_has_auto_word:
                    auto_val = None
                if auto_val is not None and int(_get(row, "is_auto") or 0) != auto_val:
                    sets.append("is_auto = ?")
                    params.append(auto_val)
                    changed.append("is_auto")

            if sets:
                # updated_at 是后加的列：极端老的库可能还没有，别因此 500
                if "updated_at" in row.keys():
                    params.extend([time.strftime("%Y-%m-%d %H:%M:%S"), card_id])
                    conn.execute(
                        "UPDATE cards SET %s, updated_at = ? WHERE card_id = ?" % ", ".join(sets),
                        params)
                else:
                    params.append(card_id)
                    conn.execute(
                        "UPDATE cards SET %s WHERE card_id = ?" % ", ".join(sets), params)
                conn.commit()
            out = dict(conn.execute("SELECT * FROM cards WHERE card_id = ?", (card_id,)).fetchone())
        finally:
            conn.close()

        if changed:
            try:
                exporter = ctx.ns.get("_export_vault_inventory")
                if callable(exporter):
                    exporter()
            except Exception:
                pass
        return {"status": "success", "card_id": card_id, "changed": changed,
                "tier_desc": str(tier_desc or ""), "tier_basis": str(tier_basis or ""),
                "card": {"card_id": out.get("card_id"),
                         "tier_key": out.get("tier_key") or "",
                         "parallel": out.get("parallel") or "",
                         "card_number": out.get("card_number") or "",
                         "is_auto": out.get("is_auto") or 0}}

    @router.post("/api/cards/{card_id}/english-query")
    def rebuild_card_english_query(card_id: str, apply: bool = True):
        """按卡面要素与 checklists 英文真值生成标准英文查价词（可选直接落库并同步雷达清单）。"""
        conn = ctx.conn()
        try:
            row = conn.execute("SELECT * FROM cards WHERE card_id = ?", (card_id,)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="卡片不存在")
            q = compose_english_query(
                ctx,
                sport=_get(row, "sport"),
                player=_get(row, "player"),
                year_set=_get(row, "year_set"),
                card_type=_get(row, "card_type"),
                serial=_get(row, "serial"),
                card_number=_get(row, "card_number"),
                parallel=_get(row, "parallel"),
                tier_key=_get(row, "tier_key"),
                grader=_get(row, "grader"),
                grade_score=_get(row, "grade_score"),
            )
            if apply and q:
                conn.execute(
                    "UPDATE cards SET search_query = ?, updated_at = ? WHERE card_id = ?",
                    (q, time.strftime("%Y-%m-%d %H:%M:%S"), card_id),
                )
                conn.commit()
        finally:
            conn.close()
        if apply and q:
            try:
                exporter = ctx.ns.get("_export_vault_inventory")
                if callable(exporter):
                    exporter()
            except Exception:
                pass
        return {"status": "success", "card_id": card_id, "search_query": q, "applied": bool(apply and q)}

    return router


# ---------------------------------------------------------------- 5. 包装（English-First 标准查价词）
PARALLEL_CN = {
    "refractor": "银折", "silver": "银折", "gold": "金折", "pink": "粉折",
    "blue": "蓝折", "purple": "紫折", "green": "绿折", "red": "红折",
    "orange": "橙折", "black": "黑折", "aqua": "水蓝折", "prizm": "波纹折",
    "sapphire": "蓝宝石折", "platinum": "白金折", "blue_porcelain": "青花瓷折",
}

PARALLEL_EN = {
    "refractor": "Refractor",
    "silver": "Silver Prizm",
    "silver_refractor": "Refractor",
    "gold": "Gold",
    "pink": "Pink",
    "blue": "Blue",
    "purple": "Purple",
    "green": "Green",
    "red": "Red",
    "orange": "Orange",
    "black": "Black",
    "aqua": "Aqua",
    "teal": "Teal",
    "prizm": "Silver Prizm",
    "sapphire": "Sapphire",
    "platinum": "Platinum",
    "blue_porcelain": "Porcelain",
    "superfractor": "Superfractor",
    "xfractor": "X-Fractor",
    "mojo": "Mojo",
    "sketch": "Sketch",
    "booklet": "Booklet",
}

_DOMESTIC_CN_SET_MARKERS = ("中国体育", "奇卡", "卡游", "杰卡", "睿卡", "中职篮", "中超")
_SERIES_DROP_NOISE_RE = re.compile(r"\b(?:Flagship|Trading\s+Cards?|Cards?)\b", re.I)
_CT_PAREN_ODDS_RE = re.compile(
    r"\((?:[^)]*(?:1:\d+|Hobby|SSP|Case\s*Hit|On-Card|Artist:|Club\s*King|GEM\s*MINT|MINT)[^)]*)\)",
    re.I,
)


def _fold_en(text):
    """折叠西欧变音符（Dončić -> Doncic, João -> Joao），保证 eBay/130point/卡淘通用命中。"""
    s = unicodedata.normalize("NFKD", str(text or ""))
    return "".join(ch for ch in s if not unicodedata.combining(ch))


def _is_domestic_cn_set(year_set="", brand=""):
    raw = "%s %s" % (year_set or "", brand or "")
    return any(m in raw for m in _DOMESTIC_CN_SET_MARKERS)


def _extract_english_player(player):
    """从 '中文名 (English Name)' 或纯英文里提取干净的 ASCII 球员名。"""
    raw = str(player or "").strip()
    if not raw:
        return ""
    m = re.search(r"[（(]([^）)]*[A-Za-z][^）)]*)[）)]", raw)
    target = m.group(1).strip() if m else raw
    # 双人卡（如 'Mirra Andreeva / Victoria Mboko'）去掉斜杠保留双人全名，但对演员角色卡只取有效英文词
    folded = _fold_en(target)
    en_parts = re.findall(r"[A-Za-z][A-Za-z'.\-]*", folded)
    if not en_parts:
        return ""
    # 去掉 Jr. 末尾句点以匹配 Checklist/eBay 习惯
    cleaned = [p.rstrip(".") if p.lower() in ("jr.", "sr.", "ii.", "iii.") else p for p in en_parts]
    return " ".join(cleaned[:6])


def _clean_english_series(year_set):
    """提取年份 + 精炼英文系列名（剔除中文备注与 'Flagship' 等卖家不写的冗余词）。"""
    raw = _fold_en(str(year_set or ""))
    raw = re.sub(r"[\u4e00-\u9fff（）()【】\[\]]+", " ", raw)
    raw = _SERIES_DROP_NOISE_RE.sub(" ", raw)
    # 统一两位跨年（如 '19-20' -> '2019-20', '25-26' -> '2025-26'）
    raw = re.sub(r"(?<!\d)(19|2\d)-(\d{2})\b", lambda m: ("20" + m.group(1) + "-" + m.group(2)) if m.group(1).startswith("2") or m.group(1) in ("18", "19") else m.group(0), raw)
    return " ".join(raw.split())


def _clean_english_card_type(card_type):
    """从 card_type 提取英文特卡/版型关键词（去掉 Base 占位、掉率括号、已单拆的编数与中文）。"""
    raw = _fold_en(str(card_type or ""))
    if not raw:
        return ""
    raw = _CT_PAREN_ODDS_RE.sub(" ", raw)
    raw = re.sub(r"[\u4e00-\u9fff（）()【】\[\]]+", " ", raw)
    raw = re.sub(r"\b\d{1,4}\s*/\s*\d{1,4}\b|/\s*\d{1,4}\b|\b1\s*of\s*1\b", " ", raw, flags=re.I)
    raw = re.sub(r"#\s*[A-Za-z0-9\-]+", " ", raw)
    raw = re.sub(r"\b(?:PSA|BGS|SGC|CGC|PCG|ACE)\s*\d+(?:\.\d+)?\b", " ", raw, flags=re.I)
    tokens = []
    for part in re.split(r"[\s\-–—/|,:]+", raw):
        if not part:
            continue
        low = part.lower()
        if low in ("base", "card", "insert", "ssp", "case", "hit", "on", "gem", "mint"):
            continue
        tokens.append(part)
    return " ".join(tokens[:6])


def _clean_english_parallel(parallel):
    raw = _fold_en(str(parallel or "")).strip()
    if not raw:
        return ""
    raw = re.sub(r"[（(][^）)]*[）)]", " ", raw)
    raw = re.sub(r"[\u4e00-\u9fff]+", " ", raw)
    raw = re.sub(r"\b\d{1,4}\s*/\s*\d{1,4}\b|/\s*\d{1,4}\b", " ", raw)
    key = " ".join(raw.split()).strip()
    if not key or key.lower() in ("base", "serialized", "base insert", "base case hit", "none"):
        return ""
    mapped = PARALLEL_EN.get(key.lower())
    if mapped:
        return mapped
    # 去掉前缀 'Base '（如 'Base Autograph' -> 'Autograph', 'Base Diamonds' -> 'Diamonds'）
    key = re.sub(r"^base\s+", "", key, flags=re.I).strip()
    return key


def _dedup_append_words(base_query, extra_text):
    if not extra_text:
        return base_query
    existing_low = set(re.findall(r"[a-z0-9]+", base_query.lower()))
    if "auto" in existing_low or "autograph" in existing_low or "autographs" in existing_low:
        existing_low.update(("auto", "autograph", "autographs", "on", "card"))
    if "rc" in existing_low or "rookie" in existing_low:
        existing_low.update(("rc", "rookie"))
    add_parts = []
    for tok in str(extra_text).split():
        norm_toks = re.findall(r"[a-z0-9]+", tok.lower())
        if not norm_toks:
            continue
        if all(nt in existing_low for nt in norm_toks):
            continue
        add_parts.append(tok)
        existing_low.update(norm_toks)
        if any(nt in ("auto", "autograph", "autographs") for nt in norm_toks):
            existing_low.update(("auto", "autograph", "autographs", "on", "card"))
    if not add_parts:
        return base_query
    return (base_query + " " + " ".join(add_parts)).strip()


def _card_numbers_compatible(card_num, anchor_num):
    """防止 Checklist 里仅有同球员 Base #10 时误把特卡 #MT-2 覆盖成 #10。"""
    cn = _norm(str(card_num or "").lstrip("#"))
    an = _norm(str(anchor_num or "").lstrip("#"))
    if not cn or not an or cn == "11":
        return True
    return cn == an or (len(an) >= 2 and (an in cn or cn in an))


def _parallel_cn(parallel):
    """把内部版型值翻成卡淘标题里真实出现的中文词（仅国产中文卡使用）。"""
    return PARALLEL_CN.get(str(parallel or "").strip().lower(), "")


def _augment_with_parallel(query, parallel, tier_key, is_cn=False):
    """无编折射卡补齐版别词并移除冗余 'Base'：国际卡补英文版别，国产卡补中文折射词。"""
    q = " ".join(str(query or "").split())
    if not q:
        return q
    par = str(parallel or "").strip()
    if not par or par.lower() in ("base", "serialized", "none"):
        return q
    if is_cn:
        if str(tier_key or "").strip() != "parallel_unnumbered":
            return q
        token = _parallel_cn(par)
        if token and token not in q:
            q = re.sub(r"\bBase\b", " ", q, flags=re.I)
            q = (" ".join(q.split()) + " " + token).strip()
        return q

    en_par = _clean_english_parallel(par)
    if not en_par:
        return q
    q = re.sub(r"\bBase\b", " ", q, flags=re.I)
    q = " ".join(q.split())
    return _dedup_append_words(q, en_par)


def compose_english_query(ctx, sport="", player="", year_set="", card_type="",
                          serial="", card_number="", parallel="", tier_key="",
                          grader="", grade_score=0):
    """生成全平台通用的标准查价关键词：
    · 国际球星卡/非体卡 → 100% 英文标准词（优先 checklists.canonical_query_en + 版别 + 卡号 + /分母 + 评级）
    · 纯国产中文系列（如中国体育/奇卡） → 保留中文核心词 + 卡号 + /分母
    """
    anchor = None
    try:
        anchor = lookup_anchor(ctx, player=player, card_number=card_number, series=year_set)
    except Exception:
        anchor = None

    is_cn = _is_domestic_cn_set(year_set, _get(anchor, "brand") if anchor else "")
    denom = _serial_token(serial)
    num_clean = str(card_number or "").strip().lstrip("#")
    if num_clean in ("1/1", "1 of 1"):
        num_clean = ""

    # 分支 A：纯国产中文系列保留中文核心词（国内独有卡种，英文拼音在卡淘反而搜不到）
    if is_cn:
        if anchor is not None and _card_numbers_compatible(num_clean, _get(anchor, "card_number")):
            q_cn = canonical_query(anchor, "cn")
        else:
            p_cn = re.sub(r"[（(][^）)]*[）)]", "", str(player or "")).strip() or str(player or "").strip()
            q_cn = " ".join(x for x in (str(year_set or "").strip(), p_cn, num_clean) if x)
        if num_clean and num_clean.lower() not in q_cn.lower():
            q_cn = (q_cn + " " + num_clean).strip()
        if denom and denom not in q_cn:
            q_cn = (q_cn + " " + denom).strip()
        return _augment_with_parallel(q_cn, parallel, tier_key, is_cn=True)

    # 分支 B：国际球星卡 / 影视非体卡 → 严格输出标准英文锚点词
    ser_en = _clean_english_series(year_set)
    ply_en = _extract_english_player(player)
    ct_en = _clean_english_card_type(card_type)

    base_en = ""
    if anchor is not None and _card_numbers_compatible(num_clean, _get(anchor, "card_number")):
        # 若 anchor 的 series 过短且与卡片实际产品线明显不符（如 'Champion' 误撞 'Topps Crystal Champions'），放弃该 anchor
        anc_ser = str(_get(anchor, "series") or "").strip().lower()
        if not (len(anc_ser) <= 8 and ser_en and anc_ser not in ser_en.lower().split()):
            cand = _fold_en(canonical_query(anchor, "en")).strip()
            cand = _SERIES_DROP_NOISE_RE.sub(" ", cand)
            cand = " ".join(re.sub(r"[\u4e00-\u9fff]+", " ", cand).split())
            if cand:
                base_en = cand

    if not base_en:
        parts = [x for x in (ser_en, ply_en) if x]
        base_en = " ".join(parts).strip()
        base_en = _dedup_append_words(base_en, ct_en)
    else:
        # 确保 checklist 标准词里一定带上品牌首词与球员英文名（防止个别记录如 Ultimate Showdown 漏写球员名）
        brand_words = [w for w in ser_en.split() if w.lower() in ("topps", "panini", "bowman", "futera", "cryptozoic")]
        if brand_words:
            base_en = _dedup_append_words(" ".join(brand_words), base_en) if brand_words[0].lower() not in base_en.lower() else base_en
        if ply_en:
            base_en = _dedup_append_words(base_en, ply_en)

    # 补齐英文平行折射色（如 True Blue / Pink Mini-Diamond / Purple Foilboard）
    en_par = _clean_english_parallel(parallel)
    if en_par:
        base_en = re.sub(r"\bBase\b", " ", base_en, flags=re.I)
        base_en = " ".join(base_en.split())
        base_en = _dedup_append_words(base_en, en_par)

    # 补齐卡号（去掉前导 # 以同时兼容卡淘子串搜索与 130point/eBay）
    if num_clean:
        has_num = bool(re.search(r"(?:^|[\s#])%s(?:\b|$)" % re.escape(num_clean), base_en, re.I))
        if not has_num:
            base_en = (base_en + " " + num_clean).strip()

    # 补齐限量编分母（如 /150、/10、1/1）
    if denom and denom not in base_en:
        base_en = (base_en + " " + denom).strip()

    # 若是已评级壳（如 PSA 10 / BGS 9.5），补齐评级标识
    g_name = str(grader or "").strip().upper()
    try:
        g_score = float(grade_score or 0)
    except (TypeError, ValueError):
        g_score = 0.0
    if g_name and g_name not in ("RAW", "裸卡", "NONE") and g_score > 0:
        slab_tag = "%s %g" % (g_name, g_score)
        if g_name.lower() not in base_en.lower():
            base_en = (base_en + " " + slab_tag).strip()
    else:
        # 兜底识别写在 card_type 里的评级壳（如 'Rookie Card #136 (PSA 10 GEM MINT)'）
        m_slab = re.search(r"\b(PSA|BGS|SGC|CGC)\s*(10|[1-9](?:\.[05])?)\b", str(card_type or ""), re.I)
        if m_slab:
            slab_tag = "%s %s" % (m_slab.group(1).upper(), m_slab.group(2))
            if m_slab.group(1).lower() not in base_en.lower():
                base_en = (base_en + " " + slab_tag).strip()

    return " ".join(base_en.split()).strip()


def _has_cjk_noise_for_intl(query, year_set):
    """判断一张国际卡的现有 search_query 是否混入了中式翻译或 'XX编'，需要升级为英文词。"""
    if _is_domestic_cn_set(year_set):
        return False
    q = str(query or "").strip()
    if not q:
        return True
    return bool(re.search(r"[\u4e00-\u9fff]", q))


def wrap_build_search_query(ctx, orig):
    """国际卡默认产出标准英文查价词，国产中文卡保留中文核心词（签名向后完全兼容）。"""

    def build_search_query(sport="", player="", year_set="", card_type="",
                           serial="", card_number="", conn=None,
                           parallel="", tier_key="", grader="", grade_score=0):
        try:
            # 若调用方（如 main.py 的 set_search_query / add_card）只传了前 5 个基础字段，
            # 尝试从库里按 (player, year_set, card_type, serial) 补读 card_number / parallel / grader
            if not card_number and not parallel and player and year_set:
                c = conn
                own_conn = False
                if c is None:
                    try:
                        c = ctx.conn()
                        own_conn = True
                    except Exception:
                        c = None
                if c is not None:
                    try:
                        r = c.execute(
                            "SELECT card_number, parallel, tier_key, grader, grade_score FROM cards "
                            "WHERE player=? AND year_set=? AND COALESCE(card_type,'')=? AND COALESCE(serial,'')=? "
                            "ORDER BY id DESC LIMIT 1",
                            (player, year_set, card_type or "", serial or ""),
                        ).fetchone()
                        if r is not None:
                            card_number = card_number or _get(r, "card_number")
                            parallel = parallel or _get(r, "parallel")
                            tier_key = tier_key or _get(r, "tier_key")
                            grader = grader or _get(r, "grader")
                            grade_score = grade_score or _get(r, "grade_score")
                    finally:
                        if own_conn:
                            c.close()

            built = compose_english_query(
                ctx, sport=sport, player=player, year_set=year_set,
                card_type=card_type, serial=serial, card_number=card_number,
                parallel=parallel, tier_key=tier_key, grader=grader, grade_score=grade_score,
            )
            if built:
                return built
        except Exception as exc:
            logger.debug("英文标准词生成异常，回退原函数：%s", exc)
        return orig(sport, player, year_set, card_type, serial)

    build_search_query._cv35_wrapped = True
    build_search_query.__wrapped__ = orig
    return build_search_query


def generate_cardhobby_short_queries(row):
    """优先调用 identity_match.cardhobby_queries 生成 5 路卡淘靶心召回词（无运动废词、带子系列与分母）。"""
    try:
        import identity_match as _im
        qs = _im.cardhobby_queries(row)
        if qs:
            return qs
    except Exception:
        pass
    player = str(_get(row, "player") or "").strip()
    year_set = str(_get(row, "year_set") or "").strip()
    card_number = str(_get(row, "card_number") or "").strip()
    card_type = str(_get(row, "card_type") or "").strip()
    serial = str(_get(row, "serial") or "").strip()

    # 1. 提取球员英文姓氏与中文别名（先去掉变音符：Dončić → Doncic，否则会被切成 "Don"）
    last_name = ""
    player_ascii = unicodedata.normalize("NFKD", player).encode("ascii", "ignore").decode("ascii")
    en_words = [w for w in re.findall(r"[A-Za-z]+", player_ascii) if len(w) >= 2]
    if en_words:
        if len(en_words) >= 3 and en_words[-3].lower() == "van" and en_words[-2].lower() == "der":
            last_name = " ".join(en_words[-3:])
        elif len(en_words) >= 2 and en_words[-2].lower() in ("de", "van", "von", "di", "da"):
            last_name = " ".join(en_words[-2:])
        else:
            last_name = en_words[-1]

    # 中文名只取姓氏段（「库珀·弗拉格」→「弗拉格」），国内挂牌几乎都只写姓
    cjk_full = re.sub(r"[（(][^）)]*[）)]", "", player)
    cjk_parts = [p for p in re.split(r"[·•・\-－—\s]+", cjk_full) if re.search(r"[\u4e00-\u9fff]", p)]
    cjk_name = "".join(re.findall(r"[\u4e00-\u9fff]+", cjk_parts[-1])) if cjk_parts else ""

    # 2. 卡号：纯数字直接用（251）；字母前缀码（MT-2 / 80BK-51 / SO-AD）整串使用，
    #    卡淘标题里常写成「#MT-2」，绝不能只截取前半段数字（80BK-51 → 80 是错的）
    num_str = ""
    cn_raw = card_number.lstrip("#").strip()
    if re.fullmatch(r"\d{1,4}", cn_raw):
        num_str = cn_raw
    elif re.fullmatch(r"[A-Za-z0-9]{1,6}-[A-Za-z0-9]{1,6}", cn_raw):
        num_str = cn_raw.upper()

    # 3. 提取分母
    denom = None
    ser_match = re.search(r"/(\d+)", serial)
    if ser_match:
        denom = ser_match.group(1)
    elif re.search(r"^\d+$", serial):
        denom = serial

    # 4. 特卡子系列名：只留特卡本名（Solus / Stainless Stars / Moment in Time），
    #    去掉编数、平行色、折射、RC/Insert/签字等修饰——这些词国内挂牌写法五花八门，放进 AND 搜索只会 0 召回
    ct_clean = ""
    if card_type and card_type.lower() not in ("base", "普卡", "base set", "refractor", "prizm"):
        ct_sub = re.sub(r"[\(\)（）\-–—/#]", " ", card_type)
        ct_sub = re.sub(r"\b\d+\b", " ", ct_sub)
        ct_sub = re.sub(
            r"\b(Insert|RC|Rookie|Card|SP|SSP|Case|Hit|Autograph|Autographs|Auto|Base|Refractor|Prizm|"
            r"True|Blue|Red|Gold|Green|Orange|Purple|Pink|Black|Silver|Sparkle|Wave|Mojo|Diamonds?|"
            r"Parallel|Numbered)\b|卡签|折射|特卡",
            " ", ct_sub, flags=re.I)
        ct_clean = " ".join(ct_sub.split())
        if len(ct_clean) < 3:
            ct_clean = ""

    # 5. 产品线核心词（按 year_set 里的真实产品线匹配；特卡名不参与，避免 Crown Jewels 这类子系列串台）
    brand_keyword = ""
    for kw, label in (
        ("National Treasures", "National Treasures"), ("Immaculate", "Immaculate"),
        ("Impeccable", "Impeccable"), ("Flawless", "Flawless"), ("Eminence", "Eminence"),
        ("Noir", "Noir"), ("Spectra", "Spectra"), ("Museum", "Museum"), ("Optic", "Optic"),
        ("Select", "Select"), ("Mosaic", "Mosaic"), ("Prizm", "Prizm"), ("Finest", "Finest"),
        ("Bowman", "Bowman"), ("Chrome", "Chrome"), ("Donruss", "Donruss"),
    ):
        if re.search(r"\b" + kw + r"\b", year_set, re.I):
            brand_keyword = label
            break

    queries = []
    # 策略 1：姓氏 + 特卡名（实测「Minaur Solus」与「de Minaur Solus」召回完全相同，不再重复占名额）
    if last_name and ct_clean:
        queries.append(f"{last_name} {ct_clean}")

    # 策略 2：姓氏 + 卡号
    if last_name and num_str:
        queries.append(f"{last_name} {num_str}")

    # 策略 3：核心系列 + 姓氏 + 分母/卡号
    if brand_keyword and last_name:
        if denom:
            queries.append(f"{brand_keyword} {last_name} {denom}")
        elif num_str:
            queries.append(f"{brand_keyword} {last_name} {num_str}")
        # 产品线 + 姓氏 兜底（高端低编卡卖家常写「05/10编」而非「/10」，带分母反而搜不到）
        queries.append(f"{brand_keyword} {last_name}")

    # 策略 4：中文名 + 核心特征
    if cjk_name:
        if ct_clean:
            queries.append(f"{cjk_name} {ct_clean}")
        if num_str:
            queries.append(f"{cjk_name} {num_str}")
        if denom:
            queries.append(f"{cjk_name} {denom}")

    # 兜底
    if not queries:
        if last_name:
            queries.append(last_name)
        elif cjk_name:
            queries.append(cjk_name)

    seen = set()
    return [q for q in queries if q and not (q in seen or seen.add(q))]


_RECALL_TTL_SEC = int(os.getenv("CV_RECALL_TTL_SEC", "21600"))   # 同一张卡 6 小时内只主动召回一次
_RECALL_MAX_QUERIES = 5
_RECALL_LAST = {}


def _parse_ch_date(raw_val):
    """解析卡淘接口返回的 EffectiveTime（如 '/Date(1795435846000)/' 或 '2026-11-22 20:30:00'）为标准北京时间字符串。"""
    s = str(raw_val or "").strip()
    if not s:
        return ""
    m = re.search(r"/Date\((\d{10,13})", s)
    if m:
        ts = int(m.group(1))
        if ts > 10_000_000_000:
            ts = ts // 1000
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
    if re.match(r"^\d{4}-\d{2}-\d{2}", s):
        return s[:19]
    return ""


def _scrape_cardhobby_sold_direct(keyword, max_pages=2, page_size=60, timeout=14):
    """直连卡淘官方已售 JSON 接口（Status=-2），精确提取 LowestPrice 与真实截标日期 EffectiveTime，并支持翻页补全。"""
    import urllib.parse
    import urllib.request
    out = []
    seen = set()
    for page in range(1, max_pages + 1):
        params = {
            "userId": "",
            "pageIndex": str(page),
            "pageSize": str(page_size),
            "searchKey": keyword,
            "searchJson": json.dumps([{"Key": "Status", "Value": -2}], separators=(",", ":")),
            "sort": "EffectiveTimeStamp",
            "sortType": "desc",
        }
        url = "https://www.cardhobby.com.cn/NewCommodity/SearchCommodity?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://www.cardhobby.com.cn/market/search",
        })
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        root = payload.get("data") or payload.get("Data") or {}
        rows = root.get("PagedMarketItemList") or []
        total = int(root.get("TotalCount") or 0)
        for r in rows:
            if not isinstance(r, dict):
                continue
            iid = str(r.get("ID") or r.get("id") or "").strip()
            title = str(r.get("Title") or r.get("title") or "").strip()
            if not iid or not title or iid in seen:
                continue
            seen.add(iid)
            try:
                price = round(float(r.get("LowestPrice") or r.get("Price") or 0), 2)
            except (TypeError, ValueError):
                price = 0.0
            dt_str = _parse_ch_date(r.get("EffectiveTime") or r.get("EffectiveDate") or r.get("LastOnTime") or r.get("EndTime"))
            out.append({
                "id": iid,
                "item_id": iid,
                "title": title,
                "price": price,
                "bid_count": int(r.get("PriceCount") or r.get("BidCount") or 0),
                "end_time": dt_str,
                "sold_date": dt_str,
                "url": "https://www.cardhobby.com.cn/market/item/" + iid,
            })
        if len(rows) < page_size or page * page_size >= total:
            break
        time.sleep(0.25)
    return out


def _scrape_cardhobby_sold(keyword, timeout=14, retries=2):
    """优先直调卡淘已售接口（保留完整 EffectiveTime 真实成交日期并支持 2 页 120 条深度），失败自动回退 8091 服务。"""
    try:
        direct_items = _scrape_cardhobby_sold_direct(keyword, max_pages=2, page_size=60, timeout=timeout)
        if direct_items is not None:
            return direct_items
    except Exception as exc:
        logger.debug("直连卡淘已售回退 8091 (%s): %s", keyword, exc)
    import urllib.request
    base = os.getenv("SCRAPLING_API_BASE", "").rstrip("/")
    if not base:
        base = "http://127.0.0.1:8091" if os.path.exists("/volume2/docker") else "http://192.168.100.200:8091"
    body = json.dumps({"keyword": keyword, "max_items": 60, "mode": "sold"},
                      ensure_ascii=False).encode("utf-8")
    last_exc = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(base + "/api/scrape/cardhobby", data=body, method="POST",
                                         headers={"Content-Type": "application/json; charset=utf-8"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if not data or data.get("status") != "success":
                return []
            return data.get("items") or []
        except Exception as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(0.8 * (attempt + 1))
    if last_exc:
        raise last_exc
    return []


def fetch_and_archive_cardhobby_sales(ctx, row, force=False, dry_run=False):
    """多路精炼短词主动召回卡淘已售成交 → 先过定价引擎同款校验 → 只把同款写入 market_sales。

    返回 dict：queries（每路短词的召回/同款条数）、matched（通过校验条数）、saved（新写入条数）。
    """
    card_id = str(_get(row, "card_id") or "")
    now = time.time()
    if not force and card_id and now - _RECALL_LAST.get(card_id, 0) < _RECALL_TTL_SEC:
        return {"skipped": "ttl", "saved": 0}
    _RECALL_LAST[card_id] = now

    short_queries = generate_cardhobby_short_queries(row)[:_RECALL_MAX_QUERIES]
    report = {"queries": [], "matched": 0, "saved": 0}
    if not short_queries:
        return report

    try:
        import pricing_engine_v1 as _pe
    except Exception as exc:          # 没有校验器就绝不入库，宁缺毋滥
        logger.debug("定价引擎不可用，跳过主动召回：%s", exc)
        return report

    conn = ctx.conn()
    try:
        card = dict(row)
        case_tokens = _pe._case_tokens(conn)
        noise_words = _pe._active_noise_words(conn)

        matched, seen = [], set()
        for i, sq in enumerate(short_queries):
            if i:
                time.sleep(0.3)        # 对卡淘温和一点，避免触发风控
            try:
                items = _scrape_cardhobby_sold(sq)
            except Exception as exc:
                logger.debug("短词 '%s' 抓取跳过：%s", sq, exc)
                report["queries"].append({"q": sq, "hit": -1, "ok": 0})
                continue
            ok_n = 0
            for s in items:
                iid = str(s.get("id") or s.get("item_id") or "")
                if not iid or iid in seen:
                    continue
                ok, _reason = _pe.anchor_check(card, s, case_tokens, noise_words=noise_words)
                if ok:
                    seen.add(iid)
                    ok_n += 1
                    matched.append((sq, s))
            report["queries"].append({"q": sq, "hit": len(items), "ok": ok_n})
        report["matched"] = len(matched)

        if dry_run or not matched:
            return report

        archived_at = time.strftime("%Y-%m-%d %H:%M:%S")
        player = str(_get(row, "player") or "")
        for sq, s in matched:
            iid = str(s.get("id") or s.get("item_id") or "")
            try:
                cur = conn.execute(
                    "INSERT INTO market_sales (item_id, keyword, title, price, sold_date,"
                    " bid_count, url, player_hint, card_id, source, archived_at, first_seen_at, anchor_ok)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'cardhobby', ?, ?, 1)"
                    " ON CONFLICT(item_id) DO UPDATE SET"
                    " card_id = excluded.card_id, anchor_ok = 1, player_hint = excluded.player_hint,"
                    " sold_date = CASE WHEN excluded.sold_date != '' THEN excluded.sold_date ELSE market_sales.sold_date END,"
                    " bid_count = CASE WHEN excluded.bid_count > 0 THEN excluded.bid_count ELSE market_sales.bid_count END,"
                    " keyword = excluded.keyword, archived_at = excluded.archived_at",
                    (iid, sq, str(s.get("title") or "").strip(), float(s.get("price") or 0),
                     str(s.get("end_time") or s.get("sold_date") or "")[:19],
                     int(s.get("bid_count") or 0),
                     str(s.get("url") or ("https://www.cardhobby.com.cn/market/item/" + iid)),
                     player, card_id, archived_at, archived_at))
                report["saved"] += cur.rowcount or 0
            except sqlite3.Error as exc:
                # 兼容若 item_id 无唯一约束的老表结构，手动 UPDATE + INSERT 兜底
                try:
                    sd_val = str(s.get("end_time") or s.get("sold_date") or "")[:19]
                    u = conn.execute(
                        "UPDATE market_sales SET card_id=?, anchor_ok=1, player_hint=?, keyword=?, archived_at=?,"
                        " sold_date = CASE WHEN ? != '' THEN ? ELSE sold_date END WHERE item_id=?",
                        (card_id, player, sq, archived_at, sd_val, sd_val, iid),
                    )
                    if not u.rowcount:
                        conn.execute(
                            "INSERT INTO market_sales (item_id, keyword, title, price, sold_date,"
                            " bid_count, url, player_hint, card_id, source, archived_at, first_seen_at, anchor_ok)"
                            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'cardhobby', ?, ?, 1)",
                            (iid, sq, str(s.get("title") or "").strip(), float(s.get("price") or 0),
                             str(s.get("end_time") or s.get("sold_date") or "")[:19],
                             int(s.get("bid_count") or 0),
                             str(s.get("url") or ("https://www.cardhobby.com.cn/market/item/" + iid)),
                             player, card_id, archived_at, archived_at),
                        )
                    report["saved"] += 1
                except sqlite3.Error as exc2:
                    logger.debug("归档成交 %s 失败：%s / %s", iid, exc, exc2)
        conn.commit()
        return report
    finally:
        conn.close()


def wrap_revalue_card(ctx, orig):
    """重估前先用真值表把 search_query（英文优先）与 parallel 补准，再交给原逻辑。"""

    def prepare(card_id):
        conn = ctx.conn()
        try:
            row = conn.execute("SELECT * FROM cards WHERE card_id = ?", (card_id,)).fetchone()
            if row is None:
                return None
            anchor = lookup_anchor(ctx, player=_get(row, "player"),
                                   card_number=_get(row, "card_number"),
                                   series=_get(row, "year_set"))
            sets, params, changed = [], [], []
            cur_par = str(_get(row, "parallel") or "").strip()
            if not cur_par and anchor is not None:
                hint = parallel_hint(anchor, _get(row, "serial"))
                if hint:
                    cur_par = hint
                    sets.append("parallel = ?")
                    params.append(hint)
                    changed.append("parallel")

            cur_query = str(_get(row, "search_query") or "").strip()
            if not cur_query or _has_cjk_noise_for_intl(cur_query, _get(row, "year_set")):
                want_query = compose_english_query(
                    ctx,
                    sport=_get(row, "sport"),
                    player=_get(row, "player"),
                    year_set=_get(row, "year_set"),
                    card_type=_get(row, "card_type"),
                    serial=_get(row, "serial"),
                    card_number=_get(row, "card_number"),
                    parallel=cur_par,
                    tier_key=_get(row, "tier_key"),
                    grader=_get(row, "grader"),
                    grade_score=_get(row, "grade_score"),
                )
                if want_query and want_query != cur_query:
                    sets.append("search_query = ?")
                    params.append(want_query)
                    changed.append("search_query")
            if sets:
                params.append(card_id)
                conn.execute("UPDATE cards SET %s WHERE card_id = ?" % ", ".join(sets), params)
                conn.commit()
            return row
        finally:
            conn.close()

    def revalue_card(card_id, apply=True, deep=False):
        try:
            row = prepare(card_id)
            if row:
                fetch_and_archive_cardhobby_sales(ctx, row)
        except Exception as exc:
            logger.debug("真值预处理/主动召回失败（不影响重估）：%s", exc)
        return orig(card_id, apply=apply, deep=deep)

    revalue_card._cv35_wrapped = True
    revalue_card.__wrapped__ = orig
    return revalue_card


# 版型 → 标题里可能出现的词（中英都收，宁可严一点也不要放普卡进来）
PARALLEL_TITLE_TOKENS = {
    "refractor": ("refractor", "折射", "银折", "x-fractor", "xfractor"),
    "silver": ("silver", "银折", "银"),
    "gold": ("gold", "金折", "金"),
    "pink": ("pink", "粉折", "粉冰", "粉"),
    "blue": ("blue", "蓝折", "蓝"),
    "purple": ("purple", "紫折", "紫"),
    "green": ("green", "绿折", "绿"),
    "red": ("red", "红折", "红"),
    "orange": ("orange", "橙折", "橙"),
    "black": ("black", "黑折", "黑"),
    "aqua": ("aqua", "水蓝"),
    "prizm": ("prizm", "波纹"),
    "sapphire": ("sapphire", "蓝宝石"),
    "platinum": ("platinum", "白金"),
    "blue_porcelain": ("青花瓷", "porcelain"),
    "rr": ("rr", "rate"),
    "masterpiece": ("masterpiece", "杰作"),
    "metal": ("metal", "金属"),
    "sketch": ("sketch", "手绘"),
    "booklet": ("booklet", "小书", "书卡"),
}


def _sales_title_hit_parallel(title, parallel):
    """标题是否真的属于该版次。

    不复用 main.py 的 `_filter_sales_by_parallel`：它 strict=True 只作用于最后一档
    回退，中间的 `parallel_any`（命中任意折射词即放行）仍会把 Base 普卡放进来，
    实测 58 条样本一条都没被剔掉。
    """
    low = str(title or "").lower()
    if not low:
        return False
    for token in PARALLEL_TITLE_TOKENS.get(str(parallel or "").strip().lower(), ()):
        if token and token in low:
            return True
    return False


def _strict_parallel_filter(sales, parallel):
    """只留同版次成交；一条不剩就返回 []（交给下游报样本不足）。"""
    kept = [s for s in (sales or []) if _sales_title_hit_parallel(s.get("title"), parallel)]
    return kept


def wrap_refresh_card_value(ctx, orig, ns):
    """估值前对「无编折射卡」做**严格**平行过滤。

    为什么必须加：main.py 里 `_filter_sales_by_parallel(..., strict=False)` 在
    没有同版成交时会**回退到全样本**，于是 2025 Topps Chrome #251 Base Refractor
    这种卡会拿 58 条 Base 普卡成交估值（¥1,544 → ¥25）。估值路径本身也没调这个
    过滤函数（只有展示路径 strict=True 调过）。

    本包装按用户拍板的口径：
      · tier_key == 'parallel_unnumbered' 且 parallel 有明确版型（非 base）
        → 严格只保留标题含该版次别名的成交；
      · 一条都不剩 → 传空样本下去，让下游如实报「样本不足」，
        绝不把普卡价混进来。
    """
    log = logging.getLogger("checklist_anchor_v35")

    def _refresh_card_value(conn, card_id, player_hint, keyword, raw_sales, tokens,
                            parallel="", card_type="", notes="", year_set="", serial="",
                            grader="", grade_score=0, is_auto=None):
        try:
            row = conn.execute("SELECT * FROM cards WHERE card_id = ?", (card_id,)).fetchone()
            tier = str(_get(row, "tier_key") or "").strip()
            par = str(parallel or _get(row, "parallel") or "").strip()
            if (tier == "parallel_unnumbered"
                    and par.lower() not in ("", "base", "serialized")
                    and raw_sales):
                kept = _strict_parallel_filter(list(raw_sales), par)
                if kept:
                    log.info("[平行过滤] %s 版型=%s 保留 %d/%d 条",
                             card_id, par, len(kept), len(raw_sales))
                    raw_sales = kept
                else:
                    log.info("[平行过滤] %s 版型=%s 无同版成交 → 报样本不足"
                             "（剔除 %d 条 Base/异版干扰）", card_id, par, len(raw_sales))
                    raw_sales = []
        except Exception as exc:
            log.debug("平行过滤异常，按原样本继续：%s", exc)
        return orig(conn, card_id, player_hint, keyword, raw_sales, tokens,
                    parallel=parallel, card_type=card_type, notes=notes,
                    year_set=year_set, serial=serial, grader=grader,
                    grade_score=grade_score, is_auto=is_auto)

    _refresh_card_value._cv35_wrapped = True
    return _refresh_card_value


def _median_num(vals):
    s = sorted(float(x) for x in vals if x and float(x) > 0)
    if not s:
        return 0.0
    m = len(s) // 2
    return s[m] if len(s) % 2 else (s[m - 1] + s[m]) / 2.0


def _build_quote_from_db_rows(rows, card):
    """把 market_sales 中已通过同款校验（anchor_ok=1）的成交组装成前端标准 market_quote 结构（支持卡淘 + eBay/130point 双轨分流）。"""
    if not rows:
        return None
    items = []
    seen = set()
    for r in rows:
        iid = str(_get(r, "item_id") or "").strip()
        price = float(_get(r, "price") or 0)
        title = str(_get(r, "title") or "").strip()
        if price <= 0 or not title:
            continue
        sig = iid or (title.lower(), round(price, 2))
        if sig in seen:
            continue
        seen.add(sig)
        d_str = str(_get(r, "sold_date") or "").strip()[:16]
        src_raw = str(_get(r, "source") or "").strip().lower()
        url = str(_get(r, "url") or "").strip()
        if not url and iid:
            if iid.startswith("ebay-"):
                url = f"https://www.ebay.com/itm/{iid[5:]}"
            elif not iid.startswith("manual-") and not iid.startswith("130p-"):
                url = f"https://www.cardhobby.com.cn/market/item/{iid}"
        cur_code = str(_get(r, "currency") or "CNY").strip().upper() or "CNY"
        orig_p = float(_get(r, "orig_price") or 0)
        fx_r = float(_get(r, "fx_rate") or 1.0)
        s_type = str(_get(r, "sale_type") or "").strip()
        is_ebay = (
            src_raw in ("ebay", "130point")
            or "ebay.com" in url.lower()
            or iid.startswith("ebay-")
            or iid.startswith("130p-")
            or cur_code == "USD"
        )
        mkt = "ebay" if is_ebay else ("manual" if src_raw == "manual" else "cardhobby")
        items.append({
            "id": iid,
            "title": title,
            "price": round(price, 2),
            "type": "sold",
            "bid_count": int(_get(r, "bid_count") or 0),
            "closed_str": d_str,
            "url": url,
            "kw": str(_get(r, "keyword") or ""),
            "market": mkt,
            "currency": cur_code,
            "orig_price": round(orig_p, 2) if orig_p > 0 else 0,
            "fx_rate": round(fx_r, 4) if fx_r > 0 else 1.0,
            "sale_type": s_type,
        })
    if not items:
        return None

    # 剔除偏离中位数 >15 倍的极端毛刺
    raw_prices = [x["price"] for x in items]
    med0 = _median_num(raw_prices)
    if len(items) >= 3 and med0 > 0:
        kept = [x for x in items if (med0 / 15.0) <= x["price"] <= (med0 * 15.0)]
        if kept:
            items = kept

    items_by_time = sorted(items, key=lambda x: x["closed_str"] or "", reverse=True)
    cn_items = [x for x in items_by_time if x["market"] != "ebay"]
    ov_items = [x for x in items_by_time if x["market"] == "ebay"]

    # 双市场主备基准：国内卡淘 >=3 笔时以国内实盘为主基准、eBay 并列对标；国内为 0 时由 eBay 实盘自动接管！
    if len(cn_items) >= 3:
        primary_items = cn_items
        primary_market = "cardhobby"
    elif len(cn_items) == 0 and len(ov_items) >= 1:
        primary_items = ov_items
        primary_market = "ebay"
    else:
        primary_items = items_by_time
        primary_market = "hybrid" if (cn_items and ov_items) else ("cardhobby" if cn_items else "ebay")

    prices = [x["price"] for x in primary_items]
    med = _median_num(prices)
    recent_med = _median_num(prices[:3])
    latest = primary_items[0]
    outlier = bool(med > 0 and len(prices) >= 3 and (latest["price"] > med * 2.5 or latest["price"] < med / 2.5))

    cn_med = _median_num([x["price"] for x in cn_items]) if cn_items else 0.0
    ov_med_rmb = _median_num([x["price"] for x in ov_items]) if ov_items else 0.0
    ov_usd_list = [x["orig_price"] for x in ov_items if x["currency"] == "USD" and x["orig_price"] > 0]
    ov_med_usd = _median_num(ov_usd_list) if ov_usd_list else 0.0

    grader = str(_get(card, "grader") or "").strip().upper()
    score = float(_get(card, "grade_score") or 0)
    if not grader or grader == "RAW" or score <= 0:
        gb = "raw"
    elif score >= 9.5:
        gb = "gem"
    elif score >= 8.5:
        gb = "nine"
    else:
        gb = "low"

    # 展示顺序：最近成交优先，最多保留 18 条供详情页渲染
    return {
        "median_rmb": int(round(med)),
        "sample_count": len(items_by_time),
        "latest_rmb": int(round(latest["price"])),
        "latest_closed": latest["closed_str"],
        "latest_market": latest["market"],
        "latest_usd": latest["orig_price"] if latest["currency"] == "USD" else 0,
        "recent_rmb": int(round(recent_med)),
        "latest_outlier": outlier,
        "primary_market": primary_market,
        "cn_count": len(cn_items),
        "cn_median_rmb": int(round(cn_med)) if cn_med > 0 else 0,
        "ebay_count": len(ov_items),
        "ebay_median_rmb": int(round(ov_med_rmb)) if ov_med_rmb > 0 else 0,
        "ebay_median_usd": round(ov_med_usd, 2) if ov_med_usd > 0 else 0,
        "updated_ts": int(time.time()),
        "basis": "sold",
        "spec_applied": True,
        "grade_bucket": gb,
        "window_days": 180,
        "search_query": latest["kw"],
        "source": "market_sales_verified",
        "samples": [{
            "title": s["title"],
            "price": s["price"],
            "type": "sold",
            "bid_count": s["bid_count"],
            "closed_str": s["closed_str"],
            "url": s["url"],
            "market": s["market"],
            "currency": s["currency"],
            "orig_price": s["orig_price"],
            "fx_rate": s["fx_rate"],
            "sale_type": s["sale_type"],
        } for s in items_by_time[:18]],
    }


_ATTACH_QUOTES_CACHE = {"mtime_key": None, "data": {}, "ts": 0.0}


def invalidate_quotes_cache():
    _ATTACH_QUOTES_CACHE["mtime_key"] = None
    _ATTACH_QUOTES_CACHE["data"] = {}
    _ATTACH_QUOTES_CACHE["ts"] = 0.0


def _unwrap_cv35(fn):
    """彻底剥离历史旧版未挂 __wrapped__ 的 _cv35_wrapped 闭包层，直达 main.py 原生函数。"""
    seen = set()
    cur = fn
    while cur is not None and id(cur) not in seen and (
        getattr(cur, "_cv35_wrapped", False) or getattr(cur, "_cv35_auto_recall", False)
    ):
        seen.add(id(cur))
        w = getattr(cur, "__wrapped__", None)
        if w is not None and w is not cur:
            cur = w
            continue
        # 从 closure 中寻找被包装的原函数
        unwrapped = None
        for cell in getattr(cur, "__closure__", None) or ():
            try:
                val = cell.cell_contents
            except ValueError:
                continue
            if callable(val) and val is not cur and not isinstance(val, type):
                if getattr(val, "__name__", "") in (
                    "_attach_quotes", "_export_vault_inventory", "sales_filtered",
                    "_wrapped_export_vault_inventory",
                ):
                    unwrapped = val
                    break
        if unwrapped is None:
            break
        cur = unwrapped
    return cur


def wrap_attach_quotes(ctx, orig):
    """打通本地 market_sales(anchor_ok=1) 与雷达 vault_quotes.json（毫秒级增量内存缓存版）：
    解决此前每次打开首页 /api/cards 对 1,500+ 条已核验记录重复跑重型正则导致的 14 秒卡顿！
      1) market_sales 中 anchor_ok=1 的记录在写入时已 100% 通过 anchor_check，列表页直接信任，零重复正则开销；
      2) 按 (DB 文件/WAL mtime + vault_quotes mtime) 维护逐卡增量字典缓存，冷启动 <200ms，热命中 <50ms！
    """
    orig_clean = _unwrap_cv35(orig)

    def _attach_quotes(cards):
        if not cards:
            return
        cids = [str(c.get("card_id") or "") for c in cards if c.get("card_id")]
        if not cids:
            return

        db_mtime = 0.0
        vq_mtime = 0.0
        try:
            db_mtime = os.path.getmtime(ctx.db_path)
            wal_path = ctx.db_path + "-wal"
            if os.path.exists(wal_path):
                db_mtime = max(db_mtime, os.path.getmtime(wal_path))
        except OSError:
            pass
        vq_path = ctx.ns.get("VAULT_QUOTES") or ""
        if vq_path:
            try:
                vq_mtime = os.path.getmtime(vq_path)
            except OSError:
                pass

        mtime_key = (round(db_mtime, 3), round(vq_mtime, 3))
        now = time.time()
        if _ATTACH_QUOTES_CACHE["mtime_key"] != mtime_key or (now - _ATTACH_QUOTES_CACHE["ts"]) > 3600.0:
            _ATTACH_QUOTES_CACHE["mtime_key"] = mtime_key
            _ATTACH_QUOTES_CACHE["data"] = {}
            _ATTACH_QUOTES_CACHE["ts"] = now

        cached_map = _ATTACH_QUOTES_CACHE["data"]
        missing_cards = []
        for card in cards:
            cid = str(card.get("card_id") or "")
            if not cid:
                continue
            entry = cached_map.get(cid)
            if entry is not None:
                card["cardhobby_queries"] = entry["qs"]
                card["cardhobby_query"] = entry["q0"]
                card["market_quote"] = entry["quote"]
            else:
                missing_cards.append(card)

        if not missing_cards:
            return

        missing_cids = [str(c.get("card_id") or "") for c in missing_cards]
        orig_clean(missing_cards)
        conn = ctx.conn()
        case_tokens, noise_words = None, None
        try:
            import pricing_engine_v1 as _pe
        except Exception:
            _pe = None
        try:
            import identity_match as _im
        except Exception:
            _im = None
        seen_pairs = set()
        try:
            placeholders = ",".join(["?"] * len(missing_cids))
            rows = conn.execute(
                "SELECT card_id, item_id, keyword, title, price, sold_date, bid_count, url, "
                "source, currency, orig_price, fx_rate, sale_type "
                "FROM market_sales WHERE anchor_ok = 1 AND price > 0 AND card_id IN (%s) "
                "ORDER BY sold_date DESC, id DESC" % placeholders,
                missing_cids,
            ).fetchall()
            seen_rows = conn.execute(
                "SELECT card_id, item_id FROM market_sales WHERE item_id != '' AND card_id IN (%s)" % placeholders,
                missing_cids,
            ).fetchall()
            seen_pairs = {(str(sr[0]), str(sr[1])) for sr in seen_rows}
        except Exception as exc:
            logger.debug("读取 market_sales 行情补全跳过：%s", exc)
            rows = []

        try:
            by_cid = {}
            for r in rows:
                lst = by_cid.setdefault(str(_get(r, "card_id") or ""), [])
                if len(lst) < 40:
                    lst.append(r)

            for card in missing_cards:
                cid = str(card.get("card_id") or "")
                ch_qs = []
                if _im is not None:
                    ch_qs = _im.cardhobby_queries(card)
                    card["cardhobby_queries"] = ch_qs
                    card["cardhobby_query"] = ch_qs[0] if ch_qs else ""
                db_rows = list(by_cid.get(cid) or [])
                cur_q = card.get("market_quote")
                extra = []
                if cur_q and cur_q.get("samples"):
                    for s in cur_q["samples"]:
                        m = re.search(r"/item/(\d+)", str(s.get("url") or ""))
                        iid = m.group(1) if m else ""
                        if iid and (cid, iid) in seen_pairs:
                            continue
                        extra.append({
                            "item_id": iid,
                            "keyword": cur_q.get("search_query") or "",
                            "title": s.get("title") or "",
                            "price": s.get("price") or 0,
                            "sold_date": s.get("closed_str") or "",
                            "bid_count": s.get("bid_count") or 0,
                            "url": s.get("url") or "",
                        })
                if extra and _pe is not None:
                    if case_tokens is None:
                        case_tokens = _pe._case_tokens(conn)
                        noise_words = _pe._active_noise_words(conn)
                    verified_extra = []
                    for r in extra:
                        ok, _ = _pe.anchor_check(
                            card,
                            {"title": _get(r, "title"), "price": _get(r, "price"), "bid_count": _get(r, "bid_count")},
                            case_tokens, noise_words=noise_words,
                        )
                        if ok:
                            verified_extra.append(r)
                    extra = verified_extra
                combined = db_rows + extra
                q_obj = _build_quote_from_db_rows(combined, card) if combined else None
                card["market_quote"] = q_obj
                cached_map[cid] = {
                    "qs": ch_qs,
                    "q0": ch_qs[0] if ch_qs else "",
                    "quote": q_obj,
                }
        finally:
            conn.close()

    _attach_quotes._cv35_wrapped = True
    _attach_quotes.__wrapped__ = orig_clean
    return _attach_quotes


def wrap_sales_filtered(ctx, orig):
    """增强 /api/cards/{id}/sales-filtered：统一输出经八维身份锁校验通过的纯净同款样本。"""
    def sales_filtered(card_id: str):
        conn = ctx.conn()
        try:
            card_row = conn.execute("SELECT * FROM cards WHERE card_id = ?", (card_id,)).fetchone()
            if card_row is None:
                return orig(card_id)
            total_player_n = conn.execute(
                "SELECT COUNT(*) FROM market_sales WHERE card_id = ? OR player_hint = ?",
                (card_id, _get(card_row, "player") or ""),
            ).fetchone()[0]
            db_rows = conn.execute(
                "SELECT item_id, keyword, title, price, sold_date, bid_count, url, "
                "source, currency, orig_price, fx_rate, sale_type "
                "FROM market_sales WHERE card_id = ? AND anchor_ok = 1 AND price > 0 "
                "ORDER BY sold_date DESC, id DESC LIMIT 60",
                (card_id,),
            ).fetchall()
            try:
                import pricing_engine_v1 as _pe
                ctoks = _pe._case_tokens(conn)
                nwords = _pe._active_noise_words(conn)
                db_rows = [
                    r for r in db_rows
                    if str(_get(r, "source") or "").lower() in ("manual", "ebay_manual")
                    or _pe.anchor_check(
                        card_row,
                        {"title": _get(r, "title"), "price": _get(r, "price"), "bid_count": _get(r, "bid_count")},
                        ctoks, noise_words=nwords,
                    )[0]
                ]
            except Exception:
                pass
        finally:
            conn.close()
        q = _build_quote_from_db_rows(db_rows, card_row)
        if not q:
            res = orig(card_id)
            if isinstance(res, dict) and res.get("status") == "success" and int(res.get("sample_count") or 0) > 0:
                # 对原返回同样做八维同款把关，杜绝假同款漏网
                try:
                    import identity_match as _im
                    kept_s = [s for s in (res.get("samples") or []) if _im.identity_match(card_row, s.get("title") or "")[0]]
                    if not kept_s:
                        return {"status": "no_quote", "card_id": card_id, "archive_count": 0, "hidden": len(res.get("samples") or [])}
                    res["samples"] = kept_s
                    res["sample_count"] = len(kept_s)
                except Exception:
                    pass
            return res
        hidden_n = max(0, int(total_player_n or 0) - q["sample_count"])
        return {
            "status": "success",
            "card_id": card_id,
            "player": _get(card_row, "player"),
            "parallel": _get(card_row, "parallel") or "",
            "samples_before": int(total_player_n or q["sample_count"]),
            "samples_after": q["sample_count"],
            "hidden": hidden_n,
            "median_rmb": q["median_rmb"],
            "sample_count": q["sample_count"],
            "filtered_note": "八维身份锁严格同款",
            "archive_count": q["sample_count"],
            "archive_earliest": q["samples"][-1]["closed_str"] if q["samples"] else "",
            "samples": q["samples"],
        }

    sales_filtered._cv35_wrapped = True
    return sales_filtered


def normalize_card_fields_in_db(conn):
    """入库守门员：自动纠正新老卡片常见的三类字段错位，从根源阻断纹理/子系列锁误判：
      1) parallel 只填了裸色词（如 'green'/'aqua'/'blue'），而 card_type 明确含纹理词（如 Geometric/Wave/Grass Court/Hyper）→ 自动补全纹理平行名；
      2) parallel 误填了纯特卡/签字子系列名（如 'Sky Write Signatures'）且无颜色与纹理 → 归一为 'Base'；
      3) parallel 写了 '/49' 等限编而 serial 为空 → 自动补入 serial。
    """
    try:
        import identity_match as _im
    except Exception:
        _im = None
    _BARE_COLOR_TITLE = {
        "green": "Green", "blue": "Blue", "aqua": "Aqua", "orange": "Orange",
        "gold": "Gold", "purple": "Purple", "red": "Red", "pink": "Pink",
        "yellow": "Yellow", "black": "Black",
    }
    _TEX_CANON = (
        ("grass court", "Grass Court Refractor"),
        ("clay court", "Clay Court Refractor"),
        ("geometric", "Geometric Refractor"),
        ("raywave", "RayWave Refractor"),
        ("wave", "Wave Refractor"),
        ("mojo", "Mojo Refractor"),
        ("hyper", "Hyper Prizm"),
        ("mini-diamond", "Mini-Diamond Refractor"),
        ("mini diamond", "Mini-Diamond Refractor"),
        ("cracked ice", "Cracked Ice"),
        ("shimmer", "Shimmer Refractor"),
    )
    rows = conn.execute("SELECT card_id, card_type, parallel, serial FROM cards").fetchall()
    fixed = []
    for r in rows:
        cid = str(r[0] or "")
        ct = str(r[1] or "").strip()
        par = str(r[2] or "").strip()
        ser = str(r[3] or "").strip()
        new_par, new_ser = par, ser
        par_low = par.lower()
        ct_low = ct.lower()

        # 1) 裸色补全纹理
        if par_low in _BARE_COLOR_TITLE:
            for tex_key, tex_label in _TEX_CANON:
                if tex_key in ct_low and tex_key not in par_low:
                    col_prefix = _BARE_COLOR_TITLE[par_low]
                    if "aqua/green" in ct_low and par_low == "aqua":
                        col_prefix = "Aqua/Green"
                    new_par = ("%s %s" % (col_prefix, tex_label)).strip()
                    break

        # 2) 纯子系列名误填进 parallel → 归一为 Base（Booklet 书卡形态除外）
        elif _im is not None and par and par_low not in ("base", "none", "booklet"):
            sub_hits = _im.detect_subsets(par)
            if sub_hits and not _im.detect_colors(par, include_silver=False) and not _im.detect_textures(par):
                if not re.search(r"/\s*\d+", par):
                    new_par = "Base"

        # 3) parallel 含 /N 而 serial 为空
        if not new_ser and re.search(r"(?<!\d)/\s*(\d{1,4})\b", par):
            m_s = re.search(r"(?<!\d)(/\s*\d{1,4})\b", par)
            if m_s and not any(x in par_low for x in ("red/blue", "aqua/green", "purple/green")):
                new_ser = m_s.group(1).replace(" ", "")

        if new_par != par or new_ser != ser:
            conn.execute(
                "UPDATE cards SET parallel = ?, serial = ? WHERE card_id = ?",
                (new_par, new_ser, cid),
            )
            fixed.append((cid, par, new_par, ser, new_ser))
    if fixed:
        conn.commit()
    return fixed


def rebind_runtime_hooks(ns):
    """轻量热重绑：供 /api/maintenance/reload 原地刷新线上运行中的钩子，不重复起后台线程。"""
    ctx = Ctx(ns)
    if not ctx.db_path:
        return {"error": "missing_db_path"}
    try:
        ensure_schema(ctx)
    except Exception:
        pass
    out = {}
    orig_aq = ns.get("_attach_quotes")
    if orig_aq is not None:
        base_aq = _unwrap_cv35(orig_aq)
        wrapped_aq = wrap_attach_quotes(ctx, base_aq)
        ns["_attach_quotes"] = wrapped_aq
        out["attach_quotes"] = "rebound"
    orig_ev = ns.get("_export_vault_inventory")
    if orig_ev is not None:
        base_ev = _unwrap_cv35(orig_ev)
        def _wrapped_export_vault_inventory(*args, **kwargs):
            res_ev = base_ev(*args, **kwargs)
            invalidate_quotes_cache()
            try:
                import threading
                def _bg_recall_new_cards():
                    try:
                        c_bg = ctx.conn()
                        try:
                            normalize_card_fields_in_db(c_bg)
                            new_rows = c_bg.execute(
                                "SELECT * FROM cards c WHERE NOT EXISTS ("
                                "  SELECT 1 FROM market_sales m WHERE m.card_id = c.card_id AND m.anchor_ok = 1"
                                ") ORDER BY c.id DESC LIMIT 3"
                            ).fetchall()
                        finally:
                            c_bg.close()
                        for nr in new_rows:
                            fetch_and_archive_cardhobby_sales(ctx, nr, force=False)
                        invalidate_quotes_cache()
                    except Exception as bg_exc:
                        logger.debug("新卡后台自动召回跳过：%s", bg_exc)
                threading.Thread(target=_bg_recall_new_cards, daemon=True).start()
            except Exception:
                pass
            return res_ev
        _wrapped_export_vault_inventory._cv35_auto_recall = True
        _wrapped_export_vault_inventory.__wrapped__ = base_ev
        ns["_export_vault_inventory"] = _wrapped_export_vault_inventory
        out["new_card_auto_recall"] = "rebound"
    orig_sf = ns.get("sales_filtered")
    if orig_sf is not None:
        base_sf = getattr(orig_sf, "__wrapped__", orig_sf)
        wrapped_sf = wrap_sales_filtered(ctx, base_sf)
        wrapped_sf.__wrapped__ = base_sf
        ns["sales_filtered"] = wrapped_sf
        app_obj = ns.get("app")
        if app_obj is not None:
            for r in getattr(app_obj, "routes", []):
                if getattr(r, "path", "") == "/api/cards/{card_id}/sales-filtered":
                    r.endpoint = wrapped_sf
                    if hasattr(r, "dependant") and hasattr(r.dependant, "call"):
                        r.dependant.call = wrapped_sf
        out["sales_filtered"] = "rebound"
    invalidate_quotes_cache()
    return out


# ---------------------------------------------------------------- 入口
def attach(ns, fastapi=None):
    """把 v3.5 全部能力挂到 main.py 的命名空间上。幂等，绝不抛异常。"""
    report = {"version": MARK_VERSION, "steps": {}}
    try:
        ctx = Ctx(ns)
        if not ctx.db_path:
            report["status"] = "error"
            report["error"] = "命名空间里没有 DB_PATH"
            return report

        # 1. 建表/迁移
        try:
            report["steps"]["schema"] = ensure_schema(ctx)
        except Exception as exc:
            logger.warning("schema 迁移失败：%s", exc)
            report["steps"]["schema"] = {"error": str(exc)}

        # 2. 接口（已注册过就跳过）
        try:
            app = ns.get("app")
            if app is None:
                raise RuntimeError("命名空间里没有 app")
            existing = {getattr(r, "path", "") for r in app.routes}
            wanted = {"/api/checklists/seed-json", "/api/checklists/lookup"}
            if wanted & existing:
                report["steps"]["routes"] = "already"
            else:
                if fastapi is None:
                    import fastapi as fastapi          # noqa: F811
                app.include_router(build_router(ctx, fastapi))
                report["steps"]["routes"] = "installed"
        except Exception as exc:
            logger.warning("接口注册失败：%s", exc)
            report["steps"]["routes"] = {"error": str(exc)}

        # 3. 真值优先查词
        try:
            orig = ns.get("build_search_query")
            if orig is None:
                report["steps"]["search_query"] = "missing"
            elif getattr(orig, "_cv35_wrapped", False):
                report["steps"]["search_query"] = "already"
            else:
                ns["build_search_query"] = wrap_build_search_query(ctx, orig)
                report["steps"]["search_query"] = "installed"
        except Exception as exc:
            logger.warning("build_search_query 包装失败：%s", exc)
            report["steps"]["search_query"] = {"error": str(exc)}

        # 4. 重估前补准字段
        try:
            orig = ns.get("revalue_card")
            if orig is None:
                report["steps"]["revalue_card"] = "missing"
            elif getattr(orig, "_cv35_wrapped", False):
                report["steps"]["revalue_card"] = "already"
            else:
                ns["revalue_card"] = wrap_revalue_card(ctx, orig)
                report["steps"]["revalue_card"] = "installed"
        except Exception as exc:
            logger.warning("revalue_card 包装失败：%s", exc)
            report["steps"]["revalue_card"] = {"error": str(exc)}

        # 4.5 估值出口交给定价引擎 v1（Exact SKU Bucket / 加权中位数 / 矩阵推演 / 锁定保护）
        try:
            import pricing_engine_v1 as _pe
            fastapi_mod = None
            try:
                import fastapi as fastapi_mod  # noqa: F401
            except Exception:
                fastapi_mod = None
            report["steps"]["pricing_engine"] = _pe.install(ns, ctx, fastapi_mod)
        except Exception as exc:
            logger.warning("定价引擎 v1 安装失败，回退 v35 简化过滤：%s", exc)
            try:
                orig_rv = ns.get("_refresh_card_value")
                if orig_rv is not None and not getattr(orig_rv, "_cv35_wrapped", False):
                    ns["_refresh_card_value"] = wrap_refresh_card_value(ctx, orig_rv, ns)
                    report["steps"]["refresh_value"] = "fallback_installed"
            except Exception as exc2:
                report["steps"]["refresh_value"] = {"error": str(exc2)}

        # 4.6 打通 market_sales(anchor_ok=1) 到列表/详情页 market_quote 与 sales-filtered，并挂钩入库守门员与新卡自动召回！
        try:
            c_init = ctx.conn()
            try:
                normalize_card_fields_in_db(c_init)
            finally:
                c_init.close()
            report["steps"]["runtime_hooks"] = rebind_runtime_hooks(ns)
        except Exception as exc:
            logger.warning("market_quote 桥接包装失败：%s", exc)
            report["steps"]["attach_quotes"] = {"error": str(exc)}

        # 5. 真值快照
        try:
            report["steps"]["export_truth"] = export_truth(ctx)
        except Exception as exc:
            logger.warning("真值快照导出失败：%s", exc)
            report["steps"]["export_truth"] = {"error": str(exc)}

        report["status"] = "ok"
        logger.info("checklist 真值锚定 v35 已挂载：%s", report["steps"])
        return report
    except Exception as exc:            # 兜底：绝不让 main.py 起不来
        logger.warning("checklist v35 挂载失败，服务按原逻辑运行：%s", exc)
        report["status"] = "error"
        report["error"] = str(exc)
        return report


# 热重载自接管：当 /api/maintenance/reload 执行 importlib.reload(checklist_anchor_v35) 时，
# 自动定位运行中的 app.main 命名空间并原地替换为最新版毫秒级缓存钩子。
import sys as _cv35_sys_mod
for _mod_name in ("app.main", "main", "__main__"):
    _m = _cv35_sys_mod.modules.get(_mod_name)
    if _m is not None and hasattr(_m, "_CV35_REPORT") and hasattr(_m, "DB_PATH"):
        try:
            rebind_runtime_hooks(_m.__dict__)
        except Exception as _rebind_exc:
            logger.warning("reload 自动重绑跳过 (%s): %s", _mod_name, _rebind_exc)

