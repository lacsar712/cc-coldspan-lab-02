# -*- coding: utf-8 -*-
"""test_cs_f02_a · 失败测甲：未绑记录仪禁止正式放行（release_svc 出证写口）。

切口：甬苗匣12 没有绑上记录仪。缺陷形态是签发写口不读绑仪记录，
未绑箱会静默盖出「正式」放行证且证数上涨。

本档钉死四件事：
1. 未绑箱走正式签发必须被拒，拒因含「记录仪」；
2. release_cert 不得为该箱新增任何证（正式证不新增，证数不涨）；
3. 拒签痕迹进中转旁路账册，拒因留在账册详情（可对箱号）；
4. 草案改正式的状态写口同样受门，不能借「改状态」绕开。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND))

from db import connect, ensure_db  # noqa: E402
from seed import seed_data  # noqa: E402
from services import intake_svc, logger_svc, release_svc  # noqa: E402
from services.linkage import formal_release_exists  # noqa: E402

BOX = "甬苗匣12"


def mount_bare_box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """挂夹具裸箱：到件已正式收货，但记录仪绑箱对空绑。"""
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


def formal_count(box_code: str = BOX) -> int:
    with connect() as conn:
        return int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM release_cert WHERE box_code=? AND status='正式'",
                (box_code,),
            ).fetchone()["c"]
        )


def all_cert_count(box_code: str = BOX) -> int:
    with connect() as conn:
        return int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM release_cert WHERE box_code=?",
                (box_code,),
            ).fetchone()["c"]
        )


def test_a1_unbound_formal_issue_must_be_rejected_and_cert_not_grow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mount_bare_box(tmp_path, monkeypatch)
    assert logger_svc.has_active_binding(BOX) is False

    before_formal = formal_count()
    before_all = all_cert_count()

    with pytest.raises(ValueError) as excinfo:
        release_svc.create_item(
            {
                "cert_no": "RC-F02-A-12",
                "box_code": BOX,
                "cert_kind": "正式",
                "status": "正式",
            },
            "柜台甲",
        )

    reason = str(excinfo.value)
    assert "记录仪" in reason, f"拒因必须点明未绑记录仪：{reason}"

    # 正式证不新增、证数不上涨
    assert formal_count() == before_formal == 0
    assert all_cert_count() == before_all == 0
    assert formal_release_exists(BOX) is False

    # 未绑偷签的痕迹收进中转旁路账册；拒因留在详情并可对箱号
    traces = release_svc.list_denied(BOX)
    assert traces, "拒签必须写入中转旁路账册"
    assert any("记录仪" in str(t.get("reject_reason") or "") for t in traces)
    detail = release_svc.get_denied(traces[0]["id"])
    assert detail is not None
    assert detail["box_code"] == BOX
    assert "记录仪" in detail["reject_reason"]


def test_a2_draft_to_formal_status_port_also_gated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mount_bare_box(tmp_path, monkeypatch)
    draft = release_svc.create_item(
        {
            "cert_no": "RC-F02-A-DRAFT",
            "box_code": BOX,
            "cert_kind": "草案",
            "status": "草案",
        },
        "柜台甲",
    )
    with pytest.raises(ValueError) as excinfo:
        release_svc.update_status(draft["id"], "正式", "柜台甲")
    assert "记录仪" in str(excinfo.value)

    still_draft = release_svc.get_item(draft["id"])
    assert still_draft is not None and still_draft["status"] == "草案"
    assert formal_count() == 0


def test_a3_bound_box_remains_issuable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """对照夹具：绑上有效记录仪后，正式签发应当成功（门只钉未绑）。"""
    mount_bare_box(tmp_path, monkeypatch)
    logger_svc.create_item(
        {"box_code": BOX, "logger_no": "LOG-YM-12", "status": "有效"},
        "fixture",
    )
    item = release_svc.create_item(
        {
            "cert_no": "RC-F02-A-OK",
            "box_code": BOX,
            "cert_kind": "正式",
            "status": "正式",
        },
        "柜台甲",
    )
    assert item["status"] == "正式"
    assert formal_count() == 1
