"""saltbrine-09 · 争用失败测：堆坨联检卡位双入库须红。

同一分级证并发两笔辊压请求，只许一笔正式入库，另一笔必须 409；
影子草案并发升正同样只许一笔成功。落库边界必须可断言。
"""
from __future__ import annotations

import threading

import pytest

from conftest import login_writer


def _seed_ready_cert(store, *, seal_code: str, cert_code: str, pool: str) -> int:
    evap_id = store.execute(
        """
        INSERT INTO sb_evap_reading(pool_code, sampled_at, brix_value, surface_temp_c,
            refract_source, operator_name, humidity_source)
        VALUES (?, '2025-12-03T02:00:00Z', 21.0, 28.0, 'manual', '测试', 'manual')
        """,
        (pool,),
    )
    seal_id = store.execute(
        """
        INSERT INTO sb_brine_seal(seal_code, evap_reading_id, sealed_at, sealed_brix, witness, status)
        VALUES (?, ?, '2025-12-03T03:00:00Z', 21.0, '质检·周岚', 'sealed')
        """,
        (seal_code, evap_id),
    )
    cert_id = store.execute(
        """
        INSERT INTO sb_crystal_grade(cert_code, brine_seal_id, grade_class, net_ton, moisture_pct,
            issued_at, issuer, qualified, voided)
        VALUES (?, ?, '优级', 9.0, 0.2, '2025-12-03T04:00:00Z', '测试', 1, 0)
        """,
        (cert_code, seal_id),
    )
    return cert_id


def _register_ready_check(c, cert_id: int, slot: str) -> None:
    reg = c.post(
        "/api/mound/joint-check/register",
        json={
            "grade_cert_id": cert_id,
            "yard_slot": slot,
            "bell_rings": 3,
            "foreman_signoff": "班长·关堰",
            "paint_dried": True,
            "plan_chop": True,
            "rest_day": False,
        },
    )
    assert reg.status_code == 200


def test_concurrent_double_stack_only_one_formal_mound(client):
    """联检卡位双入库须红：并发两请求只许一笔正式，另一笔 409。"""
    c, store = client
    login_writer(c)
    cert_id = _seed_ready_cert(
        store, seal_code="SEAL-RACE-1", cert_code="CERT-RACE-1", pool="ZF-RC1"
    )
    _register_ready_check(c, cert_id, "YK-竞垛-01")

    barrier = threading.Barrier(2)
    results: list[dict] = []
    errors: list[Exception] = []

    def worker() -> None:
        try:
            barrier.wait(timeout=10)
            r = c.post(
                "/api/mound/stack",
                json={
                    "grade_cert_id": cert_id,
                    "yard_slot": "YK-竞垛-01",
                    "stacked_ton": 9.0,
                },
            )
            results.append({"status": r.status_code, "body": r.json() if r.headers.get("content-type", "").startswith("application/json") else {}})
        except Exception as exc:  # pragma: no cover - 争用下不应抛裸异常
            errors.append(exc)

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join(timeout=20)
    t2.join(timeout=20)

    assert not errors
    assert len(results) == 2
    statuses = sorted(r["status"] for r in results)
    assert statuses == [200, 409]
    loser = next(r for r in results if r["status"] == 409)
    assert loser["body"]["detail"]["code"] in {"STACK_DUP", "MOUND_LOCKED", "MOUND_RACE"}

    formal = store.fetch_all(
        "SELECT id FROM sb_salt_mound WHERE grade_cert_id=? AND mound_status='formal'",
        (cert_id,),
    )
    shadows = store.fetch_all(
        "SELECT id FROM sb_salt_mound WHERE grade_cert_id=? AND mound_status='shadow'",
        (cert_id,),
    )
    assert len(formal) == 1
    assert len(shadows) == 0
    # 联检灯始终唯一且不串色
    lamps = [
        row for row in c.get("/api/mound/joint-lamps").json()["items"]
        if row["grade_cert_id"] == cert_id
    ]
    assert len(lamps) == 1
    assert lamps[0]["lamp"] == "green"


def test_concurrent_promote_same_shadow_draft_only_one_wins(client):
    """影子草案并发升正：只许一笔原子升正，另一笔 409，正式区不重复。"""
    c, store = client
    login_writer(c)
    cert_id = _seed_ready_cert(
        store, seal_code="SEAL-RACE-2", cert_code="CERT-RACE-2", pool="ZF-RC2"
    )
    _register_ready_check(c, cert_id, "YK-竞垛-02")

    # 先人为制造影子草案：把快照置 void 后请求入库
    seal_id = store.fetch_one(
        "SELECT brine_seal_id FROM sb_crystal_grade WHERE id=?", (cert_id,)
    )["brine_seal_id"]
    store.execute("UPDATE sb_brine_seal SET status='void' WHERE id=?", (seal_id,))
    blocked = c.post(
        "/api/mound/stack",
        json={"grade_cert_id": cert_id, "yard_slot": "YK-竞垛-02", "stacked_ton": 9.0},
    )
    assert blocked.status_code == 409
    draft = next(
        d for d in c.get("/api/mound/shadow").json()["items"]
        if d["grade_cert_id"] == cert_id
    )
    # 卤度重新齐套
    new_evap = store.execute(
        """
        INSERT INTO sb_evap_reading(pool_code, sampled_at, brix_value, surface_temp_c,
            refract_source, operator_name, humidity_source)
        VALUES ('ZF-RC2B','2025-12-03T08:00:00Z',22.0,28.0,'manual','测试','manual')
        """
    )
    new_seal = store.execute(
        """
        INSERT INTO sb_brine_seal(seal_code, evap_reading_id, sealed_at, sealed_brix, witness, status)
        VALUES ('SEAL-RACE-2S', ?, '2025-12-03T09:00:00Z', 22.0, '质检·周岚', 'sealed')
        """,
        (new_evap,),
    )
    store.execute(
        "UPDATE sb_crystal_grade SET brine_seal_id=? WHERE id=?",
        (new_seal, cert_id),
    )
    # 补封存后联检牌拓印须同窗换挂新封存批号（旧拓印随 void 快照失效）
    store.execute(
        "UPDATE sb_joint_check SET seal_rubbing_code='SEAL-RACE-2S' WHERE grade_cert_id=?",
        (cert_id,),
    )

    barrier = threading.Barrier(2)
    results: list[int] = []
    errors: list[Exception] = []

    def promote() -> None:
        try:
            barrier.wait(timeout=10)
            r = c.post(f"/api/mound/shadow/{draft['id']}/promote", json={})
            results.append(r.status_code)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    t1 = threading.Thread(target=promote)
    t2 = threading.Thread(target=promote)
    t1.start()
    t2.start()
    t1.join(timeout=20)
    t2.join(timeout=20)

    assert not errors
    assert sorted(results) == [200, 409]
    assert store.fetch_one(
        "SELECT COUNT(*) AS c FROM sb_salt_mound WHERE grade_cert_id=? AND mound_status='formal'",
        (cert_id,),
    )["c"] == 1
    assert store.fetch_one(
        "SELECT COUNT(*) AS c FROM sb_salt_mound WHERE grade_cert_id=? AND mound_status='shadow'",
        (cert_id,),
    )["c"] == 0
