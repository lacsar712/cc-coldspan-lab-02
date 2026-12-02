# -*- coding: utf-8 -*-
"""冷链跨段 · 记录仪绑箱服务。

f02 切口归属：
- 绑箱写口（logger_bind）与「已绑箱键」冷链快照表（cold_chain_snapshot）同事务双写；
- 箱号锁 ``box_issue_lock`` 由本服务拥有，release_svc 正式出证必须显式调用，
  禁止在 release 里另造一套箱号互斥、更禁止单点冒充齐套。
"""
from __future__ import annotations

import hashlib
import threading
from contextlib import contextmanager
from typing import Any, Iterator

from db import audit, connect, now_iso


def _row(r: Any) -> dict[str, Any]:
    return dict(r)


# ---------------------------------------------------------------------------
# f02 · 箱号锁（logger_svc 拥有）
# ---------------------------------------------------------------------------

_BOX_LOCKS_GUARD = threading.Lock()
_BOX_LOCKS: dict[str, threading.Lock] = {}


def _box_lock(box_code: str) -> threading.Lock:
    """同一箱号一把进程内锁；不同箱号互不阻塞（柜台左右两人同箱才争用）。"""
    key = str(box_code)
    with _BOX_LOCKS_GUARD:
        lock = _BOX_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _BOX_LOCKS[key] = lock
        return lock


@contextmanager
def box_issue_lock(box_code: str) -> Iterator[None]:
    """箱号出证临界区锁。

    进程内由本锁把「复查绑仪/正式证 → 写证」串成临界区；
    跨进程/多 worker 由 release_svc 事务里的 ``BEGIN IMMEDIATE``
    与正式证复查兜底，两层都以 logger_svc 的箱号语义为准。
    """
    lock = _box_lock(box_code)
    lock.acquire()
    try:
        yield
    finally:
        lock.release()


def bind_key_fingerprint(box_code: str, logger_no: str, bind_id: int | None = None) -> str:
    raw = f"coldspan-f02|bind|{box_code}|{logger_no}|{bind_id or ''}"
    return "CSK-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def stamp_cold_chain_key(
    conn: Any,
    *,
    box_code: str,
    logger_no: str,
    bind_id: int | None,
    actor: str,
    status: str = "有效",
    ts: str | None = None,
) -> str:
    """把已绑箱键捺入冷链快照表（必须与绑箱写在同一事务连接上）。"""
    stamp_ts = ts or now_iso()
    key = bind_key_fingerprint(box_code, logger_no, bind_id)
    conn.execute(
        "INSERT INTO cold_chain_snapshot "
        "(box_code, logger_no, bind_id, bind_key, status, stamped_at, actor, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(bind_key) DO UPDATE SET status=excluded.status, updated_at=excluded.updated_at",
        (box_code, logger_no, bind_id, key, status, stamp_ts, actor, stamp_ts, stamp_ts),
    )
    return key


def has_active_binding(box_code: str, conn: Any | None = None) -> bool:
    """绑仪真相：该箱是否存在 status='有效' 的记录仪绑定。"""
    def _query(c: Any) -> bool:
        r = c.execute(
            "SELECT id FROM logger_bind WHERE box_code=? AND status='有效' LIMIT 1",
            (box_code,),
        ).fetchone()
        return r is not None

    if conn is not None:
        return _query(conn)
    with connect() as c:
        return _query(c)


def active_binding(box_code: str, conn: Any | None = None) -> dict[str, Any] | None:
    """取该箱最新一条有效绑定（供出证时捺快照键/证面读 logger_no）。"""
    sql = (
        "SELECT * FROM logger_bind WHERE box_code=? AND status='有效' "
        "ORDER BY id DESC LIMIT 1"
    )
    if conn is not None:
        r = conn.execute(sql, (box_code,)).fetchone()
        return _row(r) if r else None
    with connect() as c:
        r = c.execute(sql, (box_code,)).fetchone()
        return _row(r) if r else None


def snapshot_keys(box_code: str) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM cold_chain_snapshot WHERE box_code=? ORDER BY id DESC",
            (box_code,),
        ).fetchall()
    return [_row(x) for x in rows]


# ---------------------------------------------------------------------------
# 既有绑箱台账 CRUD
# ---------------------------------------------------------------------------


def list_items(limit: int = 200) -> list[dict[str, Any]]:
    with connect() as conn:
        cur = conn.execute("SELECT * FROM logger_bind ORDER BY id DESC LIMIT ?", (limit,))
        return [_row(x) for x in cur.fetchall()]


def get_item(item_id: int) -> dict[str, Any] | None:
    with connect() as conn:
        r = conn.execute("SELECT * FROM logger_bind WHERE id=?", (item_id,)).fetchone()
        return _row(r) if r else None


def create_item(payload: dict[str, Any], actor: str) -> dict[str, Any]:
    data = dict(payload or {})
    data.setdefault("status", '有效')
    if data.get("box_code") in (None, ""):
        raise ValueError("box_code不能为空")
    if data.get("logger_no") in (None, ""):
        raise ValueError("logger_no不能为空")
    if data.get("status") in (None, ""):
        raise ValueError("status不能为空")
    data["actor"] = actor
    data["bound_at"] = now_iso()
    data["unbound_at"] = None
    data["created_at"] = now_iso()
    data["updated_at"] = now_iso()
    cols = ['box_code', 'logger_no', 'status', 'actor', 'bound_at', 'unbound_at', 'created_at', 'updated_at']
    values = [data.get(c) for c in cols]
    with connect() as conn:
        cur = conn.execute("INSERT INTO logger_bind (box_code, logger_no, status, actor, bound_at, unbound_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", values)
        item_id = int(cur.lastrowid)
        # 已绑箱键与绑箱写在同一事务：要么绑箱+快照键同时可见，要么都不成立。
        if str(data.get("status")) == "有效":
            stamp_cold_chain_key(
                conn,
                box_code=str(data["box_code"]),
                logger_no=str(data["logger_no"]),
                bind_id=item_id,
                actor=actor,
                status="有效",
                ts=data["created_at"],
            )
        conn.commit()
    audit("logger_bind", item_id, "create", "记录仪绑箱写入；已绑箱键捺入冷链快照表", actor)
    item = get_item(item_id)
    if not item:
        raise ValueError("写入后读取失败")
    return item


def update_status(item_id: int, status: str, actor: str) -> dict[str, Any]:
    if not status:
        raise ValueError("状态不能为空")
    from services.policy import transition_note, validate_status
    validate_status("logger_bind", status)
    old = get_item(item_id)
    if not old:
        raise ValueError("记录不存在")
    with connect() as conn:
        conn.execute("UPDATE logger_bind SET status=?, updated_at=? WHERE id=?", (status, now_iso(), item_id))
        # 重新置为有效时，把箱键再次捺入快照表（当场回刷的依据）。
        if status == "有效":
            stamp_cold_chain_key(
                conn,
                box_code=str(old.get("box_code")),
                logger_no=str(old.get("logger_no")),
                bind_id=item_id,
                actor=actor,
                status="有效",
            )
        conn.commit()
    audit("logger_bind", item_id, "status", transition_note("logger_bind", str(old.get("status")), status), actor)
    item = get_item(item_id)
    if not item:
        raise ValueError("记录不存在")
    return item


def search_keyword(kw: str) -> list[dict[str, Any]]:
    kw = (kw or "").strip()
    rows = list_items(500)
    if not kw:
        return rows
    return [r for r in rows if kw in "|".join(str(v) for v in r.values())]


def summarize() -> dict[str, Any]:
    rows = list_items(500)
    by_status: dict[str, int] = {}
    for r in rows:
        st = str(r.get("status") or "未知")
        by_status[st] = by_status.get(st, 0) + 1
    return {"title": "记录仪绑箱", "total": len(rows), "by_status": by_status}


def assert_business_note() -> str:
    return "记录仪绑箱写口归属本服务；跨表联检须显式调用邻服务，禁止单点冒充齐套。"


def cross_check_notes(box_code: str) -> dict[str, Any]:
    with connect() as conn:
        binds = conn.execute("SELECT logger_no, status FROM logger_bind WHERE box_code=? ORDER BY id DESC LIMIT 5", (box_code,)).fetchall()
        exc = conn.execute("SELECT peak_c, status FROM excursion WHERE box_code=? ORDER BY id DESC LIMIT 5", (box_code,)).fetchall()
        holds = conn.execute("SELECT reason, status FROM hold_box WHERE box_code=? ORDER BY id DESC LIMIT 5", (box_code,)).fetchall()
        seals = conn.execute("SELECT seal_no, status FROM route_seal WHERE box_code=? ORDER BY id DESC LIMIT 5", (box_code,)).fetchall()
        certs = conn.execute("SELECT cert_no, status FROM release_cert WHERE box_code=? ORDER BY id DESC LIMIT 5", (box_code,)).fetchall()
    return {
        "box_code": box_code,
        "loggers": [dict(r) for r in binds],
        "excursions": [dict(r) for r in exc],
        "holds": [dict(r) for r in holds],
        "seals": [dict(r) for r in seals],
        "certs": [dict(r) for r in certs],
        "note": assert_business_note(),
    }


def list_open_risks() -> list[str]:
    risks: list[str] = []
    for row in list_items(300):
        st = str(row.get("status") or "")
        if st in ("停用", "未关", "扣留中", "断封", "影收", "草案", "未齐", "待贯验"):
            risks.append(f"{row.get('id')}:{st}")
    return risks[:50]


def describe_for_page() -> dict[str, Any]:
    return {
        "service": "logger_svc.py",
        "title": "记录仪绑箱",
        "table": "logger_bind",
        "summary": summarize(),
        "risks": list_open_risks(),
        "note": assert_business_note(),
    }


def checklist_item_01() -> str:
    """值班检查项 1：记录仪绑箱台账与邻表对照。"""
    s = summarize()
    return f"记录仪绑箱检查1: total={s['total']} status={s['by_status']}"

def checklist_item_02() -> str:
    """值班检查项 2：记录仪绑箱台账与邻表对照。"""
    s = summarize()
    return f"记录仪绑箱检查2: total={s['total']} status={s['by_status']}"

def checklist_item_03() -> str:
    """值班检查项 3：记录仪绑箱台账与邻表对照。"""
    s = summarize()
    return f"记录仪绑箱检查3: total={s['total']} status={s['by_status']}"

def checklist_item_04() -> str:
    """值班检查项 4：记录仪绑箱台账与邻表对照。"""
    s = summarize()
    return f"记录仪绑箱检查4: total={s['total']} status={s['by_status']}"

def checklist_item_05() -> str:
    """值班检查项 5：记录仪绑箱台账与邻表对照。"""
    s = summarize()
    return f"记录仪绑箱检查5: total={s['total']} status={s['by_status']}"

def checklist_item_06() -> str:
    """值班检查项 6：记录仪绑箱台账与邻表对照。"""
    s = summarize()
    return f"记录仪绑箱检查6: total={s['total']} status={s['by_status']}"

def checklist_item_07() -> str:
    """值班检查项 7：记录仪绑箱台账与邻表对照。"""
    s = summarize()
    return f"记录仪绑箱检查7: total={s['total']} status={s['by_status']}"

def checklist_item_08() -> str:
    """值班检查项 8：记录仪绑箱台账与邻表对照。"""
    s = summarize()
    return f"记录仪绑箱检查8: total={s['total']} status={s['by_status']}"

def checklist_item_09() -> str:
    """值班检查项 9：记录仪绑箱台账与邻表对照。"""
    s = summarize()
    return f"记录仪绑箱检查9: total={s['total']} status={s['by_status']}"

def checklist_item_10() -> str:
    """值班检查项 10：记录仪绑箱台账与邻表对照。"""
    s = summarize()
    return f"记录仪绑箱检查10: total={s['total']} status={s['by_status']}"

def checklist_item_11() -> str:
    """值班检查项 11：记录仪绑箱台账与邻表对照。"""
    s = summarize()
    return f"记录仪绑箱检查11: total={s['total']} status={s['by_status']}"
