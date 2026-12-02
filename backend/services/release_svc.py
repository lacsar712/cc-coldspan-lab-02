# -*- coding: utf-8 -*-
"""冷链跨段 · 放行证服务。

f02 切口（甬苗匣12 未绑记录仪）：
- 正式出证写口 ``issue_formal`` / ``create_item(status='正式')`` 必须先经
  logger_svc 的箱号锁与绑仪真相，未绑一律拒签；
- 同一箱号的正式证互斥（锁内 + ``BEGIN IMMEDIATE`` 复查），左右两人并发
  也只能打出一张正式放行证；
- 未绑偷签/争用拒回的痕迹同事务写入中转旁路账册 ``bypass_issue_ledger``
  （旁路指纹 + 柜台签），拒因留在账册详情；
- 证册读集合敲定挂正式轨 ``release_cert``（正式集合柜台册），
  旁路轨只作留痕与影子对账，证详情不叠印两套。
"""
from __future__ import annotations

import hashlib
import uuid
from typing import Any

from db import audit, connect, now_iso
from services import logger_svc


def _row(r: Any) -> dict[str, Any]:
    return dict(r)


# ---------------------------------------------------------------------------
# f02 · 拒签异常与中转旁路账册
# ---------------------------------------------------------------------------

class FormalIssueDenied(ValueError):
    """正式签发被业务门拒回；str(exc) 即柜台可见拒因。"""

    def __init__(
        self,
        reason: str,
        *,
        trace_no: str | None = None,
        trace_id: int | None = None,
        box_code: str | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.trace_no = trace_no
        self.trace_id = trace_id
        self.box_code = box_code


F02_TRACK_FORMAL = "formal:release_cert"
F02_TRACK_BYPASS = "bypass:bypass_issue_ledger"


def _new_trace_no() -> str:
    return "BP-F02-" + uuid.uuid4().hex[:12].upper()


def _bypass_fingerprint(box_code: str, attempt_cert_no: str, actor: str, ts: str) -> str:
    raw = f"coldspan-f02|bypass|{box_code}|{attempt_cert_no}|{actor}|{ts}"
    return "FP-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _insert_bypass(
    conn: Any,
    *,
    box_code: str,
    attempt_cert_no: str | None,
    cert_kind: str | None,
    reason: str,
    actor: str,
    outcome: str,
) -> tuple[int, str]:
    """在当前事务连接上写一条中转旁路账册痕迹（同事务双写的旁路轨）。"""
    ts = now_iso()
    trace_no = _new_trace_no()
    fingerprint = _bypass_fingerprint(box_code, str(attempt_cert_no or ""), actor or "柜台", ts)
    cur = conn.execute(
        "INSERT INTO bypass_issue_ledger "
        "(trace_no, box_code, attempt_cert_no, cert_kind, track, fingerprint, "
        " reject_reason, counter_sign, outcome, actor, requested_at, created_at) "
        "VALUES (?,?,?,?, 'bypass', ?, ?, ?, ?, ?, ?, ?)",
        (
            trace_no,
            box_code,
            attempt_cert_no,
            cert_kind,
            fingerprint,
            reason,
            actor or "柜台",
            outcome,
            actor or "柜台",
            ts,
            ts,
        ),
    )
    return int(cur.lastrowid), trace_no


def list_denied(box_code: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
    """中转旁路账册：拒签痕迹列表（柜面「拒因留痕」读口）。"""
    with connect() as conn:
        if box_code:
            rows = conn.execute(
                "SELECT * FROM bypass_issue_ledger WHERE box_code=? ORDER BY id DESC LIMIT ?",
                (box_code, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM bypass_issue_ledger ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
    return [_row(x) for x in rows]


def get_denied(trace_id: int) -> dict[str, Any] | None:
    """拒签痕迹详情：拒因、箱号、旁路指纹、柜台签都在此（不与证册叠印）。"""
    with connect() as conn:
        r = conn.execute(
            "SELECT * FROM bypass_issue_ledger WHERE id=?", (trace_id,)
        ).fetchone()
    return _row(r) if r else None


def reconcile_shadow(box_code: str) -> dict[str, Any]:
    """同事务双写后的联查影子对账：正式轨 / 快照键轨 / 旁路痕轨 三读对账。"""
    with connect() as conn:
        certs = [
            _row(r)
            for r in conn.execute(
                "SELECT id, cert_no, box_code, cert_kind, status, issued_at "
                "FROM release_cert WHERE box_code=? ORDER BY id",
                (box_code,),
            ).fetchall()
        ]
        binds = [
            _row(r)
            for r in conn.execute(
                "SELECT id, logger_no, status, bound_at FROM logger_bind "
                "WHERE box_code=? ORDER BY id",
                (box_code,),
            ).fetchall()
        ]
        snaps = [
            _row(r)
            for r in conn.execute(
                "SELECT id, logger_no, bind_id, bind_key, status, stamped_at "
                "FROM cold_chain_snapshot WHERE box_code=? ORDER BY id",
                (box_code,),
            ).fetchall()
        ]
        traces = [
            _row(r)
            for r in conn.execute(
                "SELECT id, trace_no, attempt_cert_no, outcome, reject_reason, "
                "fingerprint, counter_sign, created_at "
                "FROM bypass_issue_ledger WHERE box_code=? ORDER BY id",
                (box_code,),
            ).fetchall()
        ]

    formal = [c for c in certs if c.get("status") == "正式"]
    active_binds = [b for b in binds if b.get("status") == "有效"]
    mismatches: list[str] = []
    if formal and not active_binds:
        mismatches.append("正式轨有正式证，但绑箱轨无有效记录仪（证仪各说各话）")
    if active_binds and not snaps:
        mismatches.append("绑箱轨有有效绑定，但冷链快照表无已绑箱键捺印")
    if len(formal) > 1:
        mismatches.append(f"正式轨出现 {len(formal)} 张正式证，违反一箱一正式互斥")
    for c in formal:
        if c.get("box_code") != box_code:
            mismatches.append(f"正式证 {c.get('cert_no')} 证面箱号不符")

    return {
        "box_code": box_code,
        # 签发前择定、敲定后的证册读集合：挂被选的正式轨。
        "selected_track": F02_TRACK_FORMAL,
        "formal_certs": formal,
        "cert_all": certs,
        "bindings": binds,
        "snapshot_keys": snaps,
        "bypass_traces": traces,
        "consistent": not mismatches,
        "mismatches": mismatches,
        "note": "证册读集合挂正式轨 release_cert；旁路账册只留拒签痕，详情单轨呈现、不两套叠印。",
    }


# ---------------------------------------------------------------------------
# f02 · 正式签发写口（受门 + 箱号锁）
# ---------------------------------------------------------------------------

def issue_formal(payload: dict[str, Any], actor: str) -> dict[str, Any]:
    """柜台「正式签发」唯一受保护写口。

    流程（同一箱号锁内、单一写事务）：
    1. 箱号锁由 logger_svc 拥有，保证同箱并发在进程内串行；
    2. BEGIN IMMEDIATE 拿写锁并复查，跨进程并发也只允许一张正式证；
    3. 读 logger_bind 绑仪真相（未绑 -> 写旁路账册 + 拒回）；
    4. 复查正式证互斥（已有 -> 写旁路账册 + 争用拒回）；
    5. 放行：写 release_cert 正式证（issued_at 落时刻），同事务捺冷链快照键。
    """
    data = dict(payload or {})
    cert_no = str(data.get("cert_no") or "").strip()
    box = str(data.get("box_code") or "").strip()
    cert_kind = str(data.get("cert_kind") or "正式").strip() or "正式"
    if not cert_no:
        raise ValueError("cert_no不能为空")
    if not box:
        raise ValueError("box_code不能为空")

    cert_id: int | None = None
    with logger_svc.box_issue_lock(box):
        with connect() as conn:
            # 显式立即写事务：把「复查 + 写」变成跨连接原子临界区。
            conn.execute("BEGIN IMMEDIATE")

            # 门一：未绑有效记录仪，禁止正式放行（本切口只钉这一条）。
            if not logger_svc.has_active_binding(box, conn=conn):
                reason = f"箱号 {box} 未绑有效记录仪（记录仪绑箱对空绑），禁止正式放行"
                trace_id, trace_no = _insert_bypass(
                    conn,
                    box_code=box,
                    attempt_cert_no=cert_no,
                    cert_kind=cert_kind,
                    reason=reason,
                    actor=actor,
                    outcome="未绑拒签",
                )
                conn.commit()
                audit(
                    "bypass_issue_ledger", trace_id, "issue_denied",
                    f"{reason}；痕迹 {trace_no}", actor,
                )
                raise FormalIssueDenied(reason, trace_no=trace_no, trace_id=trace_id, box_code=box)

            # 门二：同一箱号已有正式证 -> 箱号互斥，左右柜台不得打出第二张。
            existing = conn.execute(
                "SELECT cert_no FROM release_cert WHERE box_code=? AND status='正式' "
                "ORDER BY id DESC LIMIT 1",
                (box,),
            ).fetchone()
            if existing is not None:
                reason = (
                    f"箱号 {box} 已存在正式放行证 {existing['cert_no']}；"
                    "箱号互斥，左右柜台同时出证只准一张"
                )
                trace_id, trace_no = _insert_bypass(
                    conn,
                    box_code=box,
                    attempt_cert_no=cert_no,
                    cert_kind=cert_kind,
                    reason=reason,
                    actor=actor,
                    outcome="争用拒回",
                )
                conn.commit()
                audit(
                    "bypass_issue_ledger", trace_id, "issue_duplicate_blocked",
                    f"{reason}；痕迹 {trace_no}", actor,
                )
                raise FormalIssueDenied(reason, trace_no=trace_no, trace_id=trace_id, box_code=box)

            # 放行：证面栏读正式集合柜台册（release_cert），落签发时刻。
            ts = now_iso()
            active = logger_svc.active_binding(box, conn=conn)
            if active is not None:
                logger_svc.stamp_cold_chain_key(
                    conn,
                    box_code=box,
                    logger_no=str(active.get("logger_no") or ""),
                    bind_id=int(active["id"]),
                    actor=actor,
                    status="有效",
                    ts=ts,
                )
            cur = conn.execute(
                "INSERT INTO release_cert "
                "(cert_no, box_code, cert_kind, status, issued_at, void_reason, actor, created_at, updated_at) "
                "VALUES (?, ?, ?, '正式', ?, '', ?, ?, ?)",
                (cert_no, box, cert_kind, ts, actor, ts, ts),
            )
            cert_id = int(cur.lastrowid)
            conn.commit()

    audit("release_cert", cert_id, "issue_formal", f"正式签发 {cert_no} 箱号 {box}；绑仪已核、箱号互斥通过", actor)
    item = get_item(cert_id) if cert_id is not None else None
    if not item:
        raise ValueError("写入后读取失败")
    return item


# ---------------------------------------------------------------------------
# 既有证册 CRUD
# ---------------------------------------------------------------------------


def list_items(limit: int = 200) -> list[dict[str, Any]]:
    with connect() as conn:
        cur = conn.execute("SELECT * FROM release_cert ORDER BY id DESC LIMIT ?", (limit,))
        return [_row(x) for x in cur.fetchall()]


def get_item(item_id: int) -> dict[str, Any] | None:
    with connect() as conn:
        r = conn.execute("SELECT * FROM release_cert WHERE id=?", (item_id,)).fetchone()
        return _row(r) if r else None


def create_item(payload: dict[str, Any], actor: str) -> dict[str, Any]:
    data = dict(payload or {})
    data.setdefault("status", '草案')
    data.setdefault("void_reason", '')
    if data.get("cert_no") in (None, ""):
        raise ValueError("cert_no不能为空")
    if data.get("box_code") in (None, ""):
        raise ValueError("box_code不能为空")
    if data.get("cert_kind") in (None, ""):
        raise ValueError("cert_kind不能为空")
    if data.get("status") in (None, ""):
        raise ValueError("status不能为空")

    # 柜台「正式签发」无论从表单还是直调，都走受门写口；
    # 草案/作废等非现行正式态仍走通用台账写入。
    if str(data.get("status")) == "正式":
        return issue_formal(data, actor)

    data["actor"] = actor
    data["created_at"] = now_iso()
    data["updated_at"] = now_iso()
    cols = ['cert_no', 'box_code', 'cert_kind', 'status', 'void_reason', 'actor', 'created_at', 'updated_at']
    values = [data.get(c) for c in cols]
    with connect() as conn:
        cur = conn.execute("INSERT INTO release_cert (cert_no, box_code, cert_kind, status, void_reason, actor, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", values)
        conn.commit()
        item_id = int(cur.lastrowid)
    audit("release_cert", item_id, "create", "放行证写入", actor)
    item = get_item(item_id)
    if not item:
        raise ValueError("写入后读取失败")
    return item


def update_status(item_id: int, status: str, actor: str) -> dict[str, Any]:
    if not status:
        raise ValueError("状态不能为空")
    from services.policy import transition_note, validate_status
    validate_status("release_cert", status)
    old = get_item(item_id)
    if not old:
        raise ValueError("记录不存在")

    # 「改状态」把草案/作废推成正式，同样过绑仪门，禁止借状态按钮绕开。
    if status == "正式" and str(old.get("status")) != "正式":
        box = str(old.get("box_code") or "")
        if not logger_svc.has_active_binding(box):
            reason = f"箱号 {box} 未绑有效记录仪（记录仪绑箱对空绑），禁止正式放行"
            with connect() as conn:
                trace_id, trace_no = _insert_bypass(
                    conn,
                    box_code=box,
                    attempt_cert_no=str(old.get("cert_no") or ""),
                    cert_kind=str(old.get("cert_kind") or ""),
                    reason=reason,
                    actor=actor,
                    outcome="改态拒签",
                )
                conn.commit()
            audit("bypass_issue_ledger", trace_id, "issue_denied", f"{reason}；痕迹 {trace_no}", actor)
            raise FormalIssueDenied(reason, trace_no=trace_no, trace_id=trace_id, box_code=box)

    with connect() as conn:
        conn.execute("UPDATE release_cert SET status=?, updated_at=? WHERE id=?", (status, now_iso(), item_id))
        if status == "正式" and str(old.get("status")) != "正式":
            conn.execute("UPDATE release_cert SET issued_at=? WHERE id=? AND issued_at IS NULL", (now_iso(), item_id))
        conn.commit()
    audit("release_cert", item_id, "status", transition_note("release_cert", str(old.get("status")), status), actor)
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
    return {"title": "放行证", "total": len(rows), "by_status": by_status}


def assert_business_note() -> str:
    return "放行证写口归属本服务；跨表联检须显式调用邻服务，禁止单点冒充齐套。"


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
        "service": "release_svc.py",
        "title": "放行证",
        "table": "release_cert",
        "summary": summarize(),
        "risks": list_open_risks(),
        "note": assert_business_note(),
    }


def checklist_item_01() -> str:
    """值班检查项 1：放行证台账与邻表对照。"""
    s = summarize()
    return f"放行证检查1: total={s['total']} status={s['by_status']}"

def checklist_item_02() -> str:
    """值班检查项 2：放行证台账与邻表对照。"""
    s = summarize()
    return f"放行证检查2: total={s['total']} status={s['by_status']}"

def checklist_item_03() -> str:
    """值班检查项 3：放行证台账与邻表对照。"""
    s = summarize()
    return f"放行证检查3: total={s['total']} status={s['by_status']}"

def checklist_item_04() -> str:
    """值班检查项 4：放行证台账与邻表对照。"""
    s = summarize()
    return f"放行证检查4: total={s['total']} status={s['by_status']}"

def checklist_item_05() -> str:
    """值班检查项 5：放行证台账与邻表对照。"""
    s = summarize()
    return f"放行证检查5: total={s['total']} status={s['by_status']}"

def checklist_item_06() -> str:
    """值班检查项 6：放行证台账与邻表对照。"""
    s = summarize()
    return f"放行证检查6: total={s['total']} status={s['by_status']}"

def checklist_item_07() -> str:
    """值班检查项 7：放行证台账与邻表对照。"""
    s = summarize()
    return f"放行证检查7: total={s['total']} status={s['by_status']}"

def checklist_item_08() -> str:
    """值班检查项 8：放行证台账与邻表对照。"""
    s = summarize()
    return f"放行证检查8: total={s['total']} status={s['by_status']}"

def checklist_item_09() -> str:
    """值班检查项 9：放行证台账与邻表对照。"""
    s = summarize()
    return f"放行证检查9: total={s['total']} status={s['by_status']}"

def checklist_item_10() -> str:
    """值班检查项 10：放行证台账与邻表对照。"""
    s = summarize()
    return f"放行证检查10: total={s['total']} status={s['by_status']}"

def checklist_item_11() -> str:
    """值班检查项 11：放行证台账与邻表对照。"""
    s = summarize()
    return f"放行证检查11: total={s['total']} status={s['by_status']}"
