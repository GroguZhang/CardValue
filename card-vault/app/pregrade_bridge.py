# -*- coding: utf-8 -*-
"""AI 预评级与送评 ROI 测算桥接模块。

将 grading-lab 的透视矫正、居中度测量与四层评分能力桥接进 card-vault，
并结合实盘裸卡/PSA 10 价格计算「值不值得送评」ROI 经济账。
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from typing import Any, Dict, Optional

logger = logging.getLogger("pregrade_bridge")


def compute_grading_roi(
    raw_price: float,
    psa10_price: float,
    grading_fee: float = 250.0,
    gem_rate: float = 0.55,
) -> Dict[str, Any]:
    """计算送评经济账（支持任意同币种，默认人民币/美元按传入值计算）。"""
    raw = max(0.0, float(raw_price or 0))
    p10 = max(0.0, float(psa10_price or 0))
    fee = max(0.0, float(grading_fee or 0))
    rate = min(1.0, max(0.0, float(gem_rate if gem_rate is not None else 0.55)))

    if raw <= 0 or p10 <= 0:
        return {
            "available": False,
            "reason": "缺少裸卡或 PSA 10 参考价，暂无法测算送评 ROI",
            "raw_price": raw,
            "psa10_price": p10,
            "grading_fee": fee,
            "gem_rate": rate,
        }

    multiplier = round(p10 / raw, 2)
    net_if_10 = round(p10 - raw - fee, 2)
    net_if_miss = round(-fee, 2)
    expected_value = round(rate * net_if_10 + (1.0 - rate) * net_if_miss, 2)
    worth_grading = expected_value > 0 and net_if_10 > 0

    if worth_grading:
        verdict = "值得送评"
    elif net_if_10 <= 0:
        verdict = "不建议送评（10分也难回本）"
    else:
        verdict = "谨慎送评（期望收益为负）"

    return {
        "available": True,
        "worth_grading": worth_grading,
        "verdict": verdict,
        "raw_price": round(raw, 2),
        "psa10_price": round(p10, 2),
        "multiplier": multiplier,
        "grading_fee": round(fee, 2),
        "gem_rate": round(rate, 4),
        "net_if_10": net_if_10,
        "net_if_miss": net_if_miss,
        "expected_value": expected_value,
    }


def _find_grading_lab_root() -> Optional[str]:
    """定位 grading-lab 根目录（兼容 Docker 挂载 /grading-lab 与本地仓库相对路径）。"""
    candidates = [
        "/grading-lab",
        os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "grading-lab")),
    ]
    for path in candidates:
        if os.path.isdir(path) and os.path.exists(os.path.join(path, "app", "pipeline.py")):
            return path
    return None


def _resolve_photo_path(raw_path: Optional[str]) -> Optional[str]:
    """解析卡片图片路径，兼容绝对路径、相对路径与 uploads/ 文件名。"""
    if not raw_path:
        return None
    if os.path.exists(raw_path):
        return raw_path
    vault_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    for base in (os.path.join(vault_root, "uploads"), vault_root):
        candidate = os.path.join(base, raw_path)
        if os.path.exists(candidate):
            return candidate
    return None


def _try_run_grading_lab(front_path: Optional[str], back_path: Optional[str]) -> Optional[Dict[str, Any]]:
    """通过隔离子进程调用 grading-lab/app/pipeline.py，避免与 card-vault 的 app 包名冲突。"""
    resolved_front = _resolve_photo_path(front_path)
    if not resolved_front:
        return None
    lab_root = _find_grading_lab_root()
    if not lab_root:
        return None
    resolved_back = _resolve_photo_path(back_path)

    script = (
        "import json, sys, cv2\n"
        "from app.pipeline import analyze\n"
        "front = cv2.imread(sys.argv[1])\n"
        "if front is None:\n"
        "    raise SystemExit(2)\n"
        "back = cv2.imread(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2] else None\n"
        "res = analyze(front, back, signals=[])\n"
        "rpt = res.report\n"
        "subs = getattr(rpt, 'subgrades', {}) or {}\n"
        "preds = getattr(rpt, 'predictions', {}) or {}\n"
        "print(json.dumps({\n"
        "    'source': 'grading_lab',\n"
        "    'overall_score': round(float(getattr(rpt, 'overall', 0) or 0), 2),\n"
        "    'centering_score': round(float(subs.get('centering', 0) or 0), 2),\n"
        "    'corners_score': round(float(subs.get('corners', 0) or 0), 2),\n"
        "    'edges_score': round(float(subs.get('edges', 0) or 0), 2),\n"
        "    'surface_score': round(float(subs.get('surface', 0) or 0), 2),\n"
        "    'psa_est': preds.get('PSA'),\n"
        "    'bgs_est': preds.get('BGS'),\n"
        "    'tag_est': preds.get('CGC'),\n"
        "}))\n"
    )
    cmd = [sys.executable, "-c", script, resolved_front]
    if resolved_back:
        cmd.append(resolved_back)

    try:
        proc = subprocess.run(
            cmd,
            cwd=lab_root,
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        return json.loads(proc.stdout.strip().splitlines()[-1])
    except Exception as exc:
        logger.debug("grading-lab 调用跳过，使用降级预评：%s", exc)
        return None


def _ensure_pregrade_table(conn: Any) -> None:
    """确保 card_pregrades 持久化表存在。"""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS card_pregrades (
            card_id TEXT PRIMARY KEY,
            source TEXT,
            overall_score REAL DEFAULT 0,
            centering_score REAL DEFAULT 0,
            corners_score REAL DEFAULT 0,
            edges_score REAL DEFAULT 0,
            surface_score REAL DEFAULT 0,
            psa_est REAL,
            bgs_est REAL,
            tag_est REAL,
            raw_price REAL DEFAULT 0,
            psa10_price REAL DEFAULT 0,
            grading_fee REAL DEFAULT 250,
            gem_rate REAL DEFAULT 0.55,
            expected_value REAL DEFAULT 0,
            net_if_10 REAL DEFAULT 0,
            worth_grading INTEGER DEFAULT 0,
            verdict TEXT DEFAULT '',
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """
    )


def _lookup_psa10_from_history(conn: Any, card_id: str) -> float:
    """当 cards 表未记录 psa10_price 时，尝试从 card_price_history 读取最近 PSA 10 均价。"""
    try:
        row = conn.execute(
            """
            SELECT median_rmb FROM card_price_history
            WHERE card_id = ? AND UPPER(grade_bucket) LIKE '%10%' AND median_rmb > 0
            ORDER BY timestamp DESC, id DESC LIMIT 1
            """,
            (card_id,),
        ).fetchone()
        return float(row[0] or 0) if row else 0.0
    except Exception:
        return 0.0


def attach(ns: Dict[str, Any]) -> Dict[str, Any]:
    """将 /api/cards/{card_id}/pregrade 与 /api/pregrade/leaderboard 路由挂载到 FastAPI app。"""
    app = ns.get("app")
    get_db = ns.get("get_db")
    if app is None or get_db is None:
        return {"status": "skipped", "reason": "missing app or get_db"}

    existing = {getattr(r, "path", "") for r in app.routes}
    if "/api/cards/{card_id}/pregrade" in existing:
        return {"status": "already"}

    from fastapi import APIRouter, HTTPException, Query

    router = APIRouter()

    @router.post("/api/cards/{card_id}/pregrade")
    def pregrade_card(
        card_id: str,
        grading_fee: float = Query(250.0, ge=0),
        gem_rate: float = Query(0.55, ge=0.0, le=1.0),
    ):
        conn = get_db()
        try:
            row = conn.execute("SELECT * FROM cards WHERE card_id = ?", (card_id,)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="卡片不存在")

            keys = row.keys()
            raw_price = float(row["est_raw_price"] or 0) if "est_raw_price" in keys else 0.0
            psa10_price = float(row["psa10_price"] or 0) if "psa10_price" in keys else 0.0
            if psa10_price <= 0:
                psa10_price = _lookup_psa10_from_history(conn, card_id)
            front_photo = (row["img_front"] if "img_front" in keys else None) or (
                row["front_photo"] if "front_photo" in keys else None
            )
            back_photo = (row["img_back"] if "img_back" in keys else None) or (
                row["back_photo"] if "back_photo" in keys else None
            )

            lab_res = _try_run_grading_lab(front_photo, back_photo)
            if lab_res is None:
                lab_res = {
                    "source": "fallback",
                    "overall_score": 8.5,
                    "centering_score": 8.5,
                    "corners_score": 8.5,
                    "edges_score": 8.5,
                    "surface_score": 8.5,
                    "psa_est": 8,
                    "bgs_est": 8.5,
                    "tag_est": 8,
                }

            roi = compute_grading_roi(
                raw_price=raw_price,
                psa10_price=psa10_price,
                grading_fee=grading_fee,
                gem_rate=gem_rate,
            )

            _ensure_pregrade_table(conn)
            conn.execute(
                """
                INSERT OR REPLACE INTO card_pregrades (
                    card_id, source, overall_score, centering_score, corners_score,
                    edges_score, surface_score, psa_est, bgs_est, tag_est,
                    raw_price, psa10_price, grading_fee, gem_rate,
                    expected_value, net_if_10, worth_grading, verdict, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                """,
                (
                    card_id,
                    lab_res.get("source"),
                    lab_res.get("overall_score", 0),
                    lab_res.get("centering_score", 0),
                    lab_res.get("corners_score", 0),
                    lab_res.get("edges_score", 0),
                    lab_res.get("surface_score", 0),
                    lab_res.get("psa_est"),
                    lab_res.get("bgs_est"),
                    lab_res.get("tag_est"),
                    roi.get("raw_price", 0),
                    roi.get("psa10_price", 0),
                    roi.get("grading_fee", 250.0),
                    roi.get("gem_rate", 0.55),
                    roi.get("expected_value", 0),
                    roi.get("net_if_10", 0),
                    1 if roi.get("worth_grading") else 0,
                    roi.get("verdict", roi.get("reason", "")),
                ),
            )
            conn.commit()

            return {
                "status": "success",
                "card_id": card_id,
                "pregrade": lab_res,
                "roi": roi,
            }
        finally:
            conn.close()

    @router.get("/api/pregrade/leaderboard")
    def pregrade_leaderboard(
        limit: int = Query(20, ge=1, le=100),
        only_worth: bool = Query(False),
    ):
        conn = get_db()
        try:
            _ensure_pregrade_table(conn)
            where = "WHERE p.worth_grading = 1" if only_worth else ""
            rows = conn.execute(
                f"""
                SELECT p.*, c.player, c.year_set, c.card_type, c.serial, c.status
                FROM card_pregrades p
                LEFT JOIN cards c ON p.card_id = c.card_id
                {where}
                ORDER BY p.worth_grading DESC, p.expected_value DESC, p.overall_score DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            items = [dict(r) for r in rows]
            return {"status": "success", "count": len(items), "items": items}
        finally:
            conn.close()

    app.include_router(router)
    return {"status": "installed"}
