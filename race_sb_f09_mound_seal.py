#!/usr/bin/env python3
"""saltbrine-09 · 并发双请求脚本：堆坨联检卡位双入库须红。

对运行中的盐田服务发起同一分级证的两笔并发辊压请求，断言：
- 恰好一笔 200 正式入库，另一笔 409；
- 正式台账该证仅一条，联检灯唯一不串色。

仅用标准库，可在隔离模式下运行：
    python3 -I race_sb_f09_mound_seal.py --base-url http://127.0.0.1:13140
"""
from __future__ import annotations

import argparse
import json
import threading
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

WRITER = {"username": "salter", "password": "brine-demo"}


class SaltbrineClient:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = ""

    def _request(self, method: str, path: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(self.base_url + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if self.token:
            req.add_header("X-Saltbrine-Token", self.token)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return {"status": resp.status, "json": json.loads(resp.read().decode("utf-8"))}
        except urllib.error.HTTPError as exc:
            try:
                body = json.loads(exc.read().decode("utf-8"))
            except json.JSONDecodeError:
                body = {}
            return {"status": exc.code, "json": body}

    def login(self) -> None:
        out = self._request("POST", "/api/auth/login", WRITER)
        if out["status"] != 200:
            raise RuntimeError(f"登录失败: {out}")
        self.token = out["json"]["token"]

    def post(self, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._request("POST", path, payload)

    def get(self, path: str) -> Dict[str, Any]:
        return self._request("GET", path)


def build_ready_cert(cli: SaltbrineClient, slot: str) -> int:
    tide = cli.post(
        "/api/tide/ledgers",
        {
            "pond_code": "NC-F09",
            "tide_date": "2025-12-03",
            "inflow_cubic": 600,
            "salinity_start": 2.2,
            "salinity_end": 3.1,
        },
    )
    assert tide["status"] == 200, tide
    evap = cli.post(
        "/api/evap/readings/manual",
        {
            "pool_code": "NC-F09-EV",
            "brix_value": 20.5,
            "surface_temp_c": 30,
            "tide_ledger_id": tide["json"]["item"]["id"],
        },
    )
    assert evap["status"] == 200, evap
    seal = cli.post(
        "/api/seal/create",
        {"evap_reading_id": evap["json"]["item"]["id"]},
    )
    assert seal["status"] == 200, seal
    grade = cli.post(
        "/api/crystal/issue",
        {
            "brine_seal_id": seal["json"]["item"]["id"],
            "grade_class": "优级",
            "net_ton": 9.0,
            "moisture_pct": 0.2,
        },
    )
    assert grade["status"] == 200, grade
    cert_id = grade["json"]["item"]["id"]
    check = cli.post(
        "/api/mound/joint-check/register",
        {
            "grade_cert_id": cert_id,
            "yard_slot": slot,
            "bell_rings": 3,
            "foreman_signoff": "班长·关堰",
            "paint_dried": True,
            "plan_chop": True,
            "rest_day": False,
        },
    )
    assert check["status"] == 200, check
    return cert_id


def main() -> int:
    parser = argparse.ArgumentParser(description="saltbrine-09 堆坨双入库争用脚本")
    parser.add_argument("--base-url", default="http://127.0.0.1:13140")
    parser.add_argument("--slot", default="YK-竞垛-脚本")
    args = parser.parse_args()

    cli_a = SaltbrineClient(args.base_url)
    cli_b = SaltbrineClient(args.base_url)
    cli_a.login()
    cli_b.login()
    cert_id = build_ready_cert(cli_a, args.slot)

    barrier = threading.Barrier(2)
    outcomes: List[Dict[str, Any]] = []
    outcome_lock = threading.Lock()

    def fire(cli: SaltbrineClient) -> None:
        barrier.wait(timeout=15)
        res = cli.post(
            "/api/mound/stack",
            {"grade_cert_id": cert_id, "yard_slot": args.slot, "stacked_ton": 9.0},
        )
        with outcome_lock:
            outcomes.append(res)

    t1 = threading.Thread(target=fire, args=(cli_a,))
    t2 = threading.Thread(target=fire, args=(cli_b,))
    t1.start()
    t2.start()
    t1.join(timeout=30)
    t2.join(timeout=30)

    statuses = sorted(o["status"] for o in outcomes)
    print("并发双请求状态码:", statuses)
    for o in outcomes:
        print("  ->", o["status"], o["json"].get("detail", ""))

    mounds = cli_a.get("/api/mound/list")["json"]["items"]
    formal = [m for m in mounds if m.get("grade_cert_id") == cert_id]
    lamps = [
        row
        for row in cli_a.get("/api/mound/joint-lamps")["json"]["items"]
        if row["grade_cert_id"] == cert_id
    ]

    ok = True
    if statuses != [200, 409]:
        print(f"[红] 期望 [200, 409]，实得 {statuses}")
        ok = False
    if len(formal) != 1:
        print(f"[红] 正式台账该证应有 1 条，实得 {len(formal)}")
        ok = False
    if len(lamps) != 1 or lamps[0]["lamp"] != "green":
        print(f"[红] 联检灯应唯一且为绿，实得 {lamps}")
        ok = False

    if ok:
        print("[绿] 双入库卡位生效：一笔正式、一笔 409，灯色唯一。")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
