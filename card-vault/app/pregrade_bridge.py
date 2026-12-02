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
    from fastapi.responses import HTMLResponse

    router = APIRouter()

    @router.post("/api/cards/{card_id}/pregrade")
    def pregrade_card(
        card_id: str,
        grading_fee: float = Query(250.0, ge=0),
        gem_rate: float = Query(0.55, ge=0.0, le=1.0),
        calibrated_centering: Optional[float] = Query(None, ge=0.0, le=10.0),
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

            if calibrated_centering is not None:
                lab_res["centering_score"] = round(float(calibrated_centering), 2)
                min_dim = min(
                    float(lab_res.get("centering_score", 8.5)),
                    float(lab_res.get("corners_score", 8.5)),
                    float(lab_res.get("edges_score", 8.5)),
                    float(lab_res.get("surface_score", 8.5)),
                )
                lab_res["overall_score"] = round(min_dim, 2)
                lab_res["psa_est"] = round(min_dim)
                lab_res["bgs_est"] = round(min_dim + 0.5, 1) if min_dim <= 9.5 else 10.0
                lab_res["tag_est"] = round(min_dim)
                lab_res["calibrated"] = True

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

    @router.get("/api/cards/{card_id}/pregrade/report", response_class=HTMLResponse)
    def pregrade_report_html(
        card_id: str,
        grading_fee: float = Query(250.0, ge=0),
        gem_rate: float = Query(0.55, ge=0.0, le=1.0),
        calibrated_centering: Optional[float] = Query(None, ge=0.0, le=10.0),
    ):
        res = pregrade_card(
            card_id=card_id,
            grading_fee=grading_fee,
            gem_rate=gem_rate,
            calibrated_centering=calibrated_centering,
        )
        conn = get_db()
        try:
            row = conn.execute("SELECT * FROM cards WHERE card_id = ?", (card_id,)).fetchone()
            keys = row.keys() if row else []
            player = row["player"] if row and "player" in keys else card_id
            year_set = row["year_set"] if row and "year_set" in keys else ""
            card_type = row["card_type"] if row and "card_type" in keys else ""
            serial = row["serial"] if row and "serial" in keys else ""
            img_front = row["img_front"] if row and "img_front" in keys else ""
        finally:
            conn.close()

        p = res["pregrade"]
        r = res["roi"]
        overall = float(p["overall_score"])
        verdict_label = "GEM MINT" if overall >= 9.5 else ("MINT" if overall >= 9 else ("NM-MT" if overall >= 8 else "EX-MT"))
        dims = [("居中 Centering", p["centering_score"]), ("卡角 Corners", p["corners_score"]), ("边缘 Edges", p["edges_score"]), ("表面 Surface", p["surface_score"])]
        min_dim_name = min(dims, key=lambda x: float(x[1]))[0]
        bars_html = "".join(
            f'<div class="sub-box"><div class="sub-name">{name}</div><div class="sub-val">{val}</div>'
            f'<div class="bar-bg"><div class="bar-fill" style="width:{min(100, float(val)*10)}%"></div></div></div>'
            for name, val in dims
        )
        img_html = f'<img src="/uploads/{img_front}" alt="{player}">' if img_front else '<div class="no-img">暂无卡面</div>'
        roi_html = (
            f'<div class="roi-grid">'
            f'<div><span>决策结论</span><strong style="color:#34d399">{r["verdict"]} ({r["multiplier"]}x)</strong></div>'
            f'<div><span>裸卡 / PSA10</span><strong>¥{r["raw_price"]} / ¥{r["psa10_price"]}</strong></div>'
            f'<div><span>评到10分净赚</span><strong>¥{r["net_if_10"]}</strong></div>'
            f'<div><span>期望收益 (EV)</span><strong>¥{r["expected_value"]}</strong></div>'
            f'</div>'
            if r.get("available")
            else f'<p class="muted">{r.get("reason", "暂无足够价格数据测算 ROI")}</p>'
        )
        html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>CardValue Intelligence Grade · {player}</title>
<style>
  *{{box-sizing:border-box}}
  body{{margin:0;background:#07090e;color:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,'Inter','Noto Sans SC',sans-serif;line-height:1.6}}
  .wrap{{max-width:760px;margin:0 auto;padding:28px 18px 60px}}
  .topbar{{display:flex;justify-content:space-between;align-items:center;margin-bottom:22px}}
  .brand{{font-weight:700;font-size:15px;letter-spacing:.06em;color:#34d399}}
  .btn{{background:#10b981;color:#052e16;border:none;padding:9px 18px;border-radius:8px;font-weight:700;cursor:pointer;font-size:13px}}
  .slab{{background:#0d111a;border:1px solid #1e293b;border-radius:16px;padding:18px;max-width:340px;margin:0 auto 24px;text-align:center;box-shadow:0 20px 50px rgba(0,0,0,.6)}}
  .slab img{{width:100%;max-height:360px;object-fit:contain;border-radius:10px;background:#05070b}}
  .slab-foot{{margin-top:12px;padding:10px 14px;background:#090c12;border:1px solid #1e293b;border-radius:10px;display:flex;justify-content:space-between;align-items:center}}
  .slab-foot .g{{font-size:26px;font-weight:800;color:#34d399;line-height:1}}
  .hero-grade{{text-align:center;margin-bottom:26px}}
  .pill{{display:inline-block;padding:4px 12px;border-radius:999px;background:rgba(16,185,129,.12);color:#34d399;border:1px solid rgba(16,185,129,.3);font-size:11px;letter-spacing:.1em;margin-bottom:8px}}
  .big-score{{font-size:64px;font-weight:800;color:#34d399;line-height:1;margin:8px 0 4px}}
  .pred-row{{display:flex;justify-content:center;gap:10px;margin-top:14px;flex-wrap:wrap}}
  .pred{{background:#111827;border:1px solid #1f2937;padding:6px 14px;border-radius:8px;font-size:13px}}
  .pred b{{color:#f8fafc;margin-left:4px}}
  .panel{{background:#0d111a;border:1px solid #1e293b;border-radius:14px;padding:20px;margin-bottom:18px}}
  .panel h3{{margin:0 0 14px;font-size:13px;letter-spacing:.1em;text-transform:uppercase;color:#94a3b8}}
  .sub-grid{{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}}
  .sub-box{{background:#111827;border:1px solid #1f2937;border-radius:10px;padding:12px;text-align:center}}
  .sub-name{{font-size:11px;color:#94a3b8;margin-bottom:4px}}
  .sub-val{{font-size:20px;font-weight:700;color:#f8fafc;margin-bottom:8px}}
  .bar-bg{{height:6px;background:#1f2937;border-radius:999px;overflow:hidden}}
  .bar-fill{{height:100%;background:linear-gradient(90deg,#10b981,#34d399);border-radius:999px}}
  .limit-tag{{margin-top:14px;text-align:center;font-size:12px;color:#fbbf24;background:rgba(251,191,36,.08);border:1px solid rgba(251,191,36,.25);padding:6px 12px;border-radius:8px}}
  .roi-grid{{display:grid;grid-template-columns:repeat(2,1fr);gap:12px}}
  .roi-grid div{{background:#111827;border:1px solid #1f2937;border-radius:10px;padding:12px}}
  .roi-grid span{{display:block;font-size:11px;color:#94a3b8;margin-bottom:4px}}
  .roi-grid strong{{font-size:15px}}
  .muted{{color:#64748b;font-size:13px}}
  @media print{{.no-print{{display:none}} body{{background:#07090e;-webkit-print-color-adjust:exact;print-color-adjust:exact}}}}
</style></head>
<body><div class="wrap">
  <div class="topbar"><div class="brand">CARDVALUE · INTELLIGENCE GRADE</div><button class="btn no-print" onclick="window.print()">🖨️ 打印 / 导出 PDF</button></div>
  <div class="slab">{img_html}<div class="slab-foot"><div style="text-align:left"><div style="font-size:12px;font-weight:700">{player}</div><div style="font-size:10px;color:#94a3b8">{year_set}</div></div><div class="g">{overall}</div></div></div>
  <div class="hero-grade">
    <div class="pill">INTELLIGENCE GRADE</div>
    <h1 style="margin:4px 0;font-size:26px">{player}</h1>
    <div class="muted">{year_set} · {card_type} {serial}</div>
    <div class="big-score">{overall}</div>
    <div style="letter-spacing:.18em;font-weight:700;color:#34d399;font-size:14px">{verdict_label}</div>
    <div class="pred-row">
      <div class="pred">PSA <b>{p['psa_est']}</b></div>
      <div class="pred">BGS <b>{p['bgs_est']}</b></div>
      <div class="pred">TAG <b>{p['tag_est']}</b></div>
    </div>
  </div>
  <div class="panel">
    <h3>Four-Dimension Subgrades</h3>
    <div class="sub-grid">{bars_html}</div>
    <div class="limit-tag">⚠️ Limiting Factor: {min_dim_name}</div>
  </div>
  <div class="panel">
    <h3>Grading ROI Analysis</h3>
    {roi_html}
  </div>
</div></body></html>"""
        return HTMLResponse(content=html)

    app.include_router(router)
    return {"status": "installed"}
