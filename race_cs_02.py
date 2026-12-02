#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""race_cs_02 · 甬苗匣12 柜台左右两人并发双请求脚本（f02 争用验收）。

只依赖 Python 标准库，可直接用系统 python3 运行：

    python3 race_cs_02.py                       # 默认打 http://127.0.0.1:13101
    CS_BASE_URL=http://127.0.0.1:13101 python3 race_cs_02.py
    python3 race_cs_02.py --base-url http://127.0.0.1:13100

两条验收赛道：
  A.  canonical 箱「甬苗匣12」保持未绑仪：左右两人同时点正式签发，
     两张请求都必须被绑仪门拒回（拒因含「记录仪」），正式证数量不上涨，
     两条偷签痕迹都进中转旁路账册；
  B.  另挂一个已绑有效记录仪的争用箱：两人并发正式签发，必须恰好一张
     成功、另一张被箱号互斥拒回，库里该箱只有一张正式证。

退出码 0 = 全部断言通过；非 0 = 有红项。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.cookiejar import CookieJar
from typing import Any

F02_BOX = "甬苗匣12"
PASS = "PASS"
FAIL = "FAIL"


class Reporter:
    def __init__(self) -> None:
        self.checks: list[tuple[str, bool, str]] = []

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append((name, bool(ok), detail))
        print(f"[{PASS if ok else FAIL}] {name}" + (f" — {detail}" if detail else ""))
        return bool(ok)

    def summary(self) -> int:
        failed = [c for c in self.checks if not c[1]]
        print("\n" + "=" * 68)
        if failed:
            print(f"RACE_CS_02 RESULT: FAIL（{len(failed)}/{len(self.checks)} 项未过）")
            for name, _, detail in failed:
                print(f"  - {name}: {detail}")
            return 1
        print(f"RACE_CS_02 RESULT: PASS（{len(self.checks)} 项全部通过）")
        return 0


class Clerk:
    """一个柜台操作员：独立 cookie 会话（左右两人各执一端）。"""

    def __init__(self, base_url: str, username: str, password: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.jar = CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.username = username
        self.password = password

    def request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        timeout: float = 20.0,
    ) -> tuple[int, Any]:
        url = self.base_url + path
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                status = resp.status
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace")
            status = e.code
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            parsed = {"raw": raw}
        return status, parsed

    def login(self) -> None:
        status, data = self.request(
            "POST", "/api/login", {"username": self.username, "password": self.password}
        )
        if not (200 <= status < 300) or not data.get("ok"):
            raise RuntimeError(f"登录失败 status={status} data={data}")


def detail_text(data: Any) -> str:
    if not isinstance(data, dict):
        return str(data)
    detail = data.get("detail")
    if isinstance(detail, str):
        return detail
    if isinstance(detail, list):
        return "; ".join(str(d.get("msg") or d) if isinstance(d, dict) else str(d) for d in detail)
    return str(data.get("message") or data)


def list_items(clerk: Clerk, path: str) -> list[dict[str, Any]]:
    status, data = clerk.request("GET", path)
    if status != 200:
        raise RuntimeError(f"GET {path} 失败 status={status}: {data}")
    return data.get("items") or []


def formal_certs(clerk: Clerk, box: str) -> list[dict[str, Any]]:
    return [
        c
        for c in list_items(clerk, "/api/releases")
        if str(c.get("box_code")) == box and str(c.get("status")) == "正式"
    ]


def denied_traces(clerk: Clerk, box: str) -> list[dict[str, Any]]:
    q = urllib.parse.urlencode({"box_code": box})
    return list_items(clerk, f"/api/releases/denied?{q}")


def concurrent_issue(
    left: Clerk,
    right: Clerk,
    box: str,
    cert_left: str,
    cert_right: str,
) -> list[tuple[str, int, str]]:
    """左右两人凭各自会话、在屏障后同时对同一箱号点正式签发。"""
    outcomes: list[tuple[str, int, str]] = []
    barrier = threading.Barrier(2)
    lock = threading.Lock()

    def issue(clerk: Clerk, cert_no: str, actor: str) -> None:
        barrier.wait()
        status, data = clerk.request(
            "POST",
            "/api/releases",
            {
                "cert_no": cert_no,
                "box_code": box,
                "cert_kind": "正式",
                "status": "正式",
                "actor_hint": actor,
            },
        )
        with lock:
            outcomes.append((actor, status, detail_text(data)))

    t_l = threading.Thread(target=issue, args=(left, cert_left, "柜台左"))
    t_r = threading.Thread(target=issue, args=(right, cert_right, "柜台右"))
    t_l.start()
    t_r.start()
    t_l.join(timeout=30)
    t_r.join(timeout=30)
    if t_l.is_alive() or t_r.is_alive():
        raise RuntimeError("并发请求线程超时")
    # 固定顺序，便于报告
    order = {"柜台左": 0, "柜台右": 1}
    outcomes.sort(key=lambda x: order.get(x[0], 9))
    return outcomes


def scenario_unbound_canonical(rep: Reporter, args: argparse.Namespace) -> bool:
    box = args.box
    print(f"\n--- 赛道 A：canonical 未绑箱 {box} 双签（只钉未绑仪禁正式放行）---")
    left = Clerk(args.base_url, args.username, args.password)
    right = Clerk(args.base_url, args.username, args.password)
    left.login()
    right.login()

    binds = [b for b in list_items(left, "/api/loggers") if str(b.get("box_code")) == box]
    active = [b for b in binds if str(b.get("status")) == "有效"]
    rep.check(
        "A0 前置：甬苗匣12 记录仪绑箱对空绑（无有效绑定）",
        len(active) == 0,
        f"有效绑定 {len(active)} 条：{[b.get('logger_no') for b in active]}",
    )

    before = formal_certs(left, box)
    run_id = uuid.uuid4().hex[:8].upper()
    cert_l = f"RC-R02A-L-{run_id}"
    cert_r = f"RC-R02A-R-{run_id}"
    outcomes = concurrent_issue(left, right, box, cert_l, cert_r)
    for actor, status, reason in outcomes:
        print(f"  {actor} -> HTTP {status} | {reason}")

    both_rejected = all(status >= 400 for _, status, _ in outcomes)
    reasons_ok = all("记录仪" in reason for _, _, reason in outcomes)
    rep.check("A1 左右双请求都被拒回（HTTP 4xx）", both_rejected, str(outcomes))
    rep.check("A2 两条拒因都点明未绑记录仪", reasons_ok, str([r for _, _, r in outcomes]))

    after = formal_certs(left, box)
    attempt_nos = {cert_l, cert_r}
    leaked = [c.get("cert_no") for c in after if c.get("cert_no") in attempt_nos]
    rep.check(
        "A3 正式证不新增、证数不上涨（两张尝试证号均未盖成正式证）",
        len(after) == len(before) and not leaked,
        f"before={len(before)} after={len(after)} leaked={leaked}",
    )

    traces = denied_traces(left, box)
    mine = [t for t in traces if t.get("attempt_cert_no") in attempt_nos]
    rep.check(
        "A4 两条偷签痕迹收进中转旁路账册且拒因留在详情",
        len(mine) == 2 and all("记录仪" in str(t.get("reject_reason") or "") for t in mine),
        f"本次痕迹 {len(mine)} 条",
    )
    if mine:
        tid = mine[0]["id"]
        status, detail = left.request("GET", f"/api/releases/denied/{tid}")
        item = detail.get("item") if isinstance(detail, dict) else None
        rep.check(
            "A5 拒因详情可打开且箱号对得上甬苗匣12",
            status == 200 and bool(item) and item.get("box_code") == box
            and "记录仪" in str(item.get("reject_reason") or "")
            and bool(item.get("fingerprint")) and bool(item.get("counter_sign")),
            f"status={status} item={item}",
        )
    return all(c[1] for c in rep.checks if c[0].startswith("A"))


def scenario_mutex_bound(rep: Reporter, args: argparse.Namespace) -> bool:
    print("\n--- 赛道 B：已绑箱同号争用（箱号锁 / 一箱一正式）---")
    left = Clerk(args.base_url, args.username, args.password)
    right = Clerk(args.base_url, args.username, args.password)
    left.login()
    right.login()

    run_id = uuid.uuid4().hex[:10].upper()
    box = f"RACE-CS02-LOCK-{run_id}"
    lot_no = f"LOT-R02-{run_id}"
    logger_no = f"LOG-R02-{run_id}"

    st, data = left.request(
        "POST",
        "/api/intake",
        {
            "lot_no": lot_no,
            "box_code": box,
            "lane_code": "L-A2",
            "product_sku": "SKU-RACE-02",
            "qty": 8,
            "status": "正式收货",
        },
    )
    rep.check("B0a 争用夹具到件挂入", 200 <= st < 300, f"HTTP {st} {detail_text(data)}")
    st, data = left.request(
        "POST", "/api/loggers", {"box_code": box, "logger_no": logger_no, "status": "有效"}
    )
    rep.check("B0b 争用夹具绑上有效记录仪（成为合格出证箱）", 200 <= st < 300, f"HTTP {st} {detail_text(data)}")

    cert_l = f"RC-R02B-L-{run_id}"
    cert_r = f"RC-R02B-R-{run_id}"
    outcomes = concurrent_issue(left, right, box, cert_l, cert_r)
    for actor, status, reason in outcomes:
        print(f"  {actor} -> HTTP {status} | {reason}")

    oks = [o for o in outcomes if o[1] < 300]
    denied = [o for o in outcomes if o[1] >= 400]
    rep.check("B1 恰好一人签发成功、另一人被拒", len(oks) == 1 and len(denied) == 1, str(outcomes))
    mutex_reason = any(
        any(word in reason for word in ("互斥", "重复", "已存在正式"))
        for _, _, reason in denied
    )
    rep.check("B2 被拒方拒因点明箱号互斥/重复出证", mutex_reason, str([r for _, _, r in denied]))

    certs = formal_certs(left, box)
    rep.check(
        "B3 同一箱号只有一张正式放行证（箱号不出现第二张证）",
        len(certs) == 1 and certs[0].get("box_code") == box,
        f"正式证={[(c.get('cert_no'), c.get('box_code')) for c in certs]}",
    )
    traces = denied_traces(left, box)
    rep.check(
        "B4 争用被拦一方留有旁路拒痕",
        len(traces) >= 1 and any(
            any(w in str(t.get("reject_reason") or "") for w in ("互斥", "重复", "已存在正式"))
            for t in traces
        ),
        f"痕迹 {len(traces)} 条",
    )
    return all(c[1] for c in rep.checks if c[0].startswith("B"))


def main() -> int:
    parser = argparse.ArgumentParser(description="race_cs_02 甬苗匣12 并发双请求验收")
    parser.add_argument("--base-url", default=os.environ.get("CS_BASE_URL", "http://127.0.0.1:13101"))
    parser.add_argument("--username", default=os.environ.get("CS_USER", "dispatcher"))
    parser.add_argument("--password", default=os.environ.get("CS_PASS", "coldspan"))
    parser.add_argument("--box", default=F02_BOX)
    parser.add_argument("--skip-bound-scenario", action="store_true", help="只跑甬苗匣12未绑赛道")
    args = parser.parse_args()

    print(f"race_cs_02 · base={args.base_url} · box={args.box} · ts={time.strftime('%Y-%m-%d %H:%M:%S')}")
    rep = Reporter()
    try:
        scenario_unbound_canonical(rep, args)
    except Exception as exc:  # 环境/登录类失败也算红
        rep.check("A 赛道执行", False, repr(exc))
    if not args.skip_bound_scenario:
        try:
            scenario_mutex_bound(rep, args)
        except Exception as exc:
            rep.check("B 赛道执行", False, repr(exc))
    return rep.summary()


if __name__ == "__main__":
    sys.exit(main())
