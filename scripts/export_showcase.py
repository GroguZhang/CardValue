#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""导出用于个人展示站（如 GroguZhang.github.io）的脱敏卡片 JSON。

严格使用公开字段白名单，过滤 cost_price、notes、price_lock_floor 等隐私数据。
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from typing import Any, Dict, List, Optional

PUBLIC_FIELDS = (
    "card_id",
    "sport",
    "player",
    "year_set",
    "card_type",
    "serial",
    "grading_verdict",
    "img_front",
    "img_back",
)


def export_cards(
    db_path: str,
    *,
    status: Optional[str] = "在库",
    limit: int = 50,
    include_est_price: bool = True,
) -> List[Dict[str, Any]]:
    """从 SQLite 读取并脱敏导出精选卡片列表。"""
    if not os.path.exists(db_path):
        raise FileNotFoundError(f"数据库不存在: {db_path}")

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(cards)").fetchall()}
        fields = [f for f in PUBLIC_FIELDS if f in cols]
        if include_est_price and "est_raw_price" in cols:
            fields.append("est_raw_price")

        where = "WHERE status = ?" if (status and "status" in cols) else ""
        params: List[Any] = [status] if where else []
        order = "ORDER BY est_raw_price DESC, id DESC" if "est_raw_price" in cols else "ORDER BY id DESC"
        params.append(limit)

        sql = f"SELECT {', '.join(fields)} FROM cards {where} {order} LIMIT ?"
        rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="导出脱敏后的展示站卡片 JSON")
    parser.add_argument("--db", default="card-vault/data/cards.mock.db", help="SQLite 数据库路径")
    parser.add_argument("--out", default="", help="输出 JSON 文件路径（留空则打印到标准输出）")
    parser.add_argument("--status", default="在库", help="按状态过滤（默认：在库；传空字符串表示不过滤）")
    parser.add_argument("--limit", type=int, default=50, help="最大导出数量")
    parser.add_argument("--hide-price", action="store_true", help="同时隐藏 est_raw_price")
    args = parser.parse_args()

    items = export_cards(
        args.db,
        status=args.status or None,
        limit=args.limit,
        include_est_price=not args.hide_price,
    )
    payload = json.dumps({"count": len(items), "items": items}, ensure_ascii=False, indent=2)
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(payload + "\n")
        print(f"已导出 {len(items)} 张脱敏卡片到 {args.out}")
    else:
        print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
