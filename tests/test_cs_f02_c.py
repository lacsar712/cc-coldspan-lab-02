# -*- coding: utf-8 -*-
"""test_cs_f02_c · 争用失败测：同一箱号被柜台左右两人同时出证。

缺陷形态：出证写口对箱号没有互斥，两个并发请求各拿一个 cert_no
就能为同一箱号打出两张正式放行证。箱号锁归属 logger_svc，
release_svc 出证写口必须显式调用邻服务的箱号锁与绑仪真相。

本档钉死：
1. 已绑合格箱上两个线程并发正式签发：恰好一张成功、一张被互斥拒回，
   库里该箱只有一张正式证，且证面箱号就是目标箱；
2. 未绑的甬苗匣12 并发双签：两张都被绑仪门拒回，正式证为零，
   两条偷签痕迹都进旁路账册；
3. 被争用拦下的一方也要留下拒因痕迹。
"""
from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND))

from db import connect, ensure_db  # noqa: E402
from seed import seed_data  # noqa: E402
from services import intake_svc, logger_svc, release_svc  # noqa: E402

BOX = "甬苗匣12"


def mount_box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, bound: bool) -> str:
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
    if bound:
        logger_svc.create_item(
            {"box_code": BOX, "logger_no": "LOG-YM-12", "status": "有效"},
            "fixture",
        )
    return BOX


def formal_rows(box_code: str = BOX):
    with connect() as conn:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT cert_no, box_code, status FROM release_cert "
                "WHERE box_code=? AND status='正式' ORDER BY id",
                (box_code,),
            ).fetchall()
        ]


def _race_two_clerks(cert_left: str, cert_right: str):
    outcomes: list[tuple[str, str]] = []
    barrier = threading.Barrier(2)

    def clerk(cert_no: str, actor: str) -> None:
        barrier.wait()
        try:
            item = release_svc.create_item(
                {
                    "cert_no": cert_no,
                    "box_code": BOX,
                    "cert_kind": "正式",
                    "status": "正式",
                },
                actor,
            )
            outcomes.append(("ok", str(item["cert_no"])))
        except Exception as exc:  # 柜台拒回是预期路径
            outcomes.append(("denied", str(exc)))

    t_left = threading.Thread(target=clerk, args=(cert_left, "柜台左"))
    t_right = threading.Thread(target=clerk, args=(cert_right, "柜台右"))
    t_left.start()
    t_right.start()
    t_left.join(timeout=15)
    t_right.join(timeout=15)
    assert not t_left.is_alive() and not t_right.is_alive(), "并发线程超时"
    return outcomes


def test_c1_bound_box_concurrent_issue_has_box_mutex(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mount_box(tmp_path, monkeypatch, bound=True)

    outcomes = _race_two_clerks("RC-F02-C-LEFT", "RC-F02-C-RIGHT")

    assert len(outcomes) == 2, outcomes
    oks = [o for o in outcomes if o[0] == "ok"]
    denied = [o for o in outcomes if o[0] == "denied"]
    assert len(oks) == 1, f"必须恰好一张正式证成功，实际：{outcomes}"
    assert len(denied) == 1, f"另一人必须被箱号互斥拒回，实际：{outcomes}"
    assert any(
        any(word in reason for word in ("互斥", "重复", "已存在正式"))
        for _, reason in denied
    ), f"拒因必须点明箱号互斥/重复出证：{denied}"

    rows = formal_rows()
    assert len(rows) == 1, f"箱号不得出现第二张正式证：{rows}"
    assert rows[0]["box_code"] == BOX, "证面箱号必须对得上甬苗匣12"

    traces = release_svc.list_denied(BOX)
    assert traces, "被争用拦下的一方必须留下拒因痕迹"
    assert any("互斥" in str(t.get("reject_reason") or "") or "重复" in str(t.get("reject_reason") or "")
               or "已存在正式" in str(t.get("reject_reason") or "") for t in traces)


def test_c2_unbound_canonical_box_dual_requests_both_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mount_box(tmp_path, monkeypatch, bound=False)
    assert logger_svc.has_active_binding(BOX) is False

    outcomes = _race_two_clerks("RC-F02-D-LEFT", "RC-F02-D-RIGHT")

    assert len(outcomes) == 2, outcomes
    assert all(kind == "denied" and "记录仪" in reason for kind, reason in outcomes), outcomes
    assert formal_rows() == []
    traces = release_svc.list_denied(BOX)
    assert len(traces) >= 2, f"两次偷签都应进旁路账册：{len(traces)}"
    assert all(t["box_code"] == BOX for t in traces)
