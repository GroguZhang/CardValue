# -*- coding: utf-8 -*-
"""个人展示站脱敏导出脚本单元测试。"""

import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from scripts.export_showcase import export_cards  # noqa: E402


def test_export_showcase_desensitizes_private_fields():
    db_path = os.path.join(ROOT, "card-vault", "data", "cards.mock.db")
    items = export_cards(db_path, status="在库", limit=10)
    assert len(items) >= 1
    for item in items:
        assert "card_id" in item
        assert "player" in item
        assert "cost_price" not in item
        assert "notes" not in item
        assert "price_lock_floor" not in item
