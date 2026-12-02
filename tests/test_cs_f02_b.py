# -*- coding: utf-8 -*-
"""test_cs_f02_b · 失败测乙：齐套灯在未绑仪时必须熄灭（survey_svc 齐套灯写口）。

缺陷形态：交班贯验页可以对「甬苗匣12」这种没有有效记录仪的箱子
直接写入 kit_light=齐套，齐套灯亮着还能往下走，与证册/绑箱各说各话。

本档钉死：
1. 未绑箱写入「齐套」灯必须被 survey_svc 写口拒绝，拒因含记录仪；
2. 库内不得留下未绑箱的齐套灯行；
3. 读侧实读灯以绑仪真相为准：即使存在历史/旁路写入的齐套值，
   未绑时 resolve_kit_light 仍回「未齐」（灯熄灭）。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND))

from db import connect, ensure_db  # noqa: E402
from seed import seed_data  # noqa: E402
from services import intake_svc, logger_svc, survey_svc  # noqa: E402
from services.linkage import explain_blockers  # noqa: E402

BOX = "甬苗匣12"


def mount_bare_box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("COLDSPAN_DATA", str(tmp_path))
    ensure_db()
    seed_data()
    with connect() as conn:
        conn.execute("DELETE FROM intake_lot WHERE box_code=?", (BOX,))
        conn.commit()
    intake_svc.create_item(
        {
            "lot_no": "LOT-F02-YM12",
            "box_code": BOX,
            "lane_code": "L-A2",
            "product_sku": "SKU-YM-12",
            "qty": 12,
            "status": "正式收货",
        },
        "fixture",
    )
    return BOX


def green_lamp_rows(box_code: str = BOX) -> int:
    with connect() as conn:
        return int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM handoff_survey WHERE box_code=? AND kit_light='齐套'",
                (box_code,),
            ).fetchone()["c"]
        )


def test_b1_green_lamp_write_for_unbound_box_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mount_bare_box(tmp_path, monkeypatch)
    assert logger_svc.has_active_binding(BOX) is False

    with pytest.raises(ValueError) as excinfo:
        survey_svc.create_item(
            {
                "survey_no": "SV-F02-B-12",
                "box_code": BOX,
                "kit_light": "齐套",
                "status": "待贯验",
            },
            "柜台乙",
        )
    assert "记录仪" in str(excinfo.value)
    assert green_lamp_rows() == 0
    assert any("记录仪" in r for r in explain_blockers(BOX))


def test_b2_stale_green_lamp_is_extinguished_by_binding_truth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mount_bare_box(tmp_path, monkeypatch)
    # 先合法写入未齐灯，再模拟历史脏写把灯改成齐套（绕过写口）
    survey_svc.create_item(
        {
            "survey_no": "SV-F02-B-LEGACY",
            "box_code": BOX,
            "kit_light": "未齐",
            "status": "待贯验",
        },
        "历史数据",
    )
    with connect() as conn:
        conn.execute(
            "UPDATE handoff_survey SET kit_light='齐套' WHERE survey_no=?",
            ("SV-F02-B-LEGACY",),
        )
        conn.commit()

    # 读侧齐套灯必须按绑仪真相熄灭，不能沿用旧绿
    assert survey_svc.resolve_kit_light(BOX) == "未齐"
    lamp = survey_svc.kit_light_state(BOX)
    assert lamp["kit_light"] == "未齐"
    assert lamp["binding_ok"] is False


def test_b3_bound_box_can_light_kit_lamp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mount_bare_box(tmp_path, monkeypatch)
    logger_svc.create_item(
        {"box_code": BOX, "logger_no": "LOG-YM-12", "status": "有效"},
        "fixture",
    )
    survey = survey_svc.create_item(
        {
            "survey_no": "SV-F02-B-OK",
            "box_code": BOX,
            "kit_light": "齐套",
            "status": "待贯验",
        },
        "柜台乙",
    )
    assert survey["kit_light"] == "齐套"
    assert survey_svc.resolve_kit_light(BOX) == "齐套"
