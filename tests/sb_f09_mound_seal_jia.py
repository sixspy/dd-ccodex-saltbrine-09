"""saltbrine-09 · 甲写法测试：堆坨正式入库与封存卤度快照捆进同一数据库事务。

正确性口径（甲）：
- 缺封存快照则整笔失败，正式入库区零增；
- 被拒入库意图只进影子匣并打印拒条；
- 快照绑定与正式入库同事务，事务内任何故障整体回滚；
- 盐仓持久服务只见证意图，不得绕过联检写正式；
- 盐务规则服务拒绝任何「无快照放行」开关，配置不得放行。
"""
from __future__ import annotations

import pytest

from backend.brine_seal_flow import BrineSealFlow
from backend.mound_flow import SaltMoundFlow
from backend.policy import BrinePolicy, PolicyViolation
from conftest import login_writer


def _formal_count(store) -> int:
    return store.fetch_one(
        "SELECT COUNT(*) AS c FROM sb_salt_mound WHERE mound_status='formal'"
    )["c"]


def _shadow_count(store) -> int:
    return store.fetch_one(
        "SELECT COUNT(*) AS c FROM sb_salt_mound WHERE mound_status='shadow'"
    )["c"]


def _seed_cert_with_void_seal(store, *, seal_code: str = "SEAL-F09-VOID", cert_code: str = "CERT-F09-NOSEAL") -> int:
    """造一条「分级证合格、但封存快照已失效（等于无封存）」的链。"""
    evap_id = store.execute(
        """
        INSERT INTO sb_evap_reading(pool_code, sampled_at, brix_value, surface_temp_c,
            refract_source, operator_name, humidity_source)
        VALUES ('ZF-F09','2025-12-03T02:00:00Z',20.0,28.0,'manual','测试','manual')
        """
    )
    seal_id = store.execute(
        """
        INSERT INTO sb_brine_seal(seal_code, evap_reading_id, sealed_at, sealed_brix, witness, status)
        VALUES (?, ?, '2025-12-03T03:00:00Z', 20.0, '质检·周岚', 'void')
        """,
        (seal_code, evap_id),
    )
    cert_id = store.execute(
        """
        INSERT INTO sb_crystal_grade(cert_code, brine_seal_id, grade_class, net_ton, moisture_pct,
            issued_at, issuer, qualified, voided)
        VALUES (?, ?, '优级', 8.0, 0.2, '2025-12-03T04:00:00Z', '测试', 1, 0)
        """,
        (cert_code, seal_id),
    )
    return cert_id


def _seed_cert_with_sealed_snapshot(store, *, seal_code: str = "SEAL-F09-OK", cert_code: str = "CERT-F09-OK") -> int:
    evap_id = store.execute(
        """
        INSERT INTO sb_evap_reading(pool_code, sampled_at, brix_value, surface_temp_c,
            refract_source, operator_name, humidity_source)
        VALUES ('ZF-F09B','2025-12-03T05:00:00Z',21.0,29.0,'manual','测试','manual')
        """
    )
    seal_id = store.execute(
        """
        INSERT INTO sb_brine_seal(seal_code, evap_reading_id, sealed_at, sealed_brix, witness, status)
        VALUES (?, ?, '2025-12-03T06:00:00Z', 21.0, '质检·周岚', 'sealed')
        """,
        (seal_code, evap_id),
    )
    cert_id = store.execute(
        """
        INSERT INTO sb_crystal_grade(cert_code, brine_seal_id, grade_class, net_ton, moisture_pct,
            issued_at, issuer, qualified, voided)
        VALUES (?, ?, '优级', 6.0, 0.18, '2025-12-03T07:00:00Z', '测试', 1, 0)
        """,
        (cert_code, seal_id),
    )
    return cert_id


def test_repro_no_seal_batch_still_rolls_into_yard(client):
    """复现：无封存批当前仍能辊压入库 —— 甲口径下必须 409 且正式台账零增。"""
    c, store = client
    login_writer(c)
    cert_id = _seed_cert_with_void_seal(store)
    before_formal = _formal_count(store)

    resp = c.post(
        "/api/mound/stack",
        json={"grade_cert_id": cert_id, "yard_slot": "YK-歇日-09", "stacked_ton": 8.0},
    )

    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "SEAL_SNAPSHOT_MISSING"
    assert _formal_count(store) == before_formal
    assert store.fetch_one(
        "SELECT id FROM sb_salt_mound WHERE grade_cert_id=? AND mound_status='formal'",
        (cert_id,),
    ) is None


def test_rejected_intent_only_enters_shadow_box_with_reject_chit(client):
    """缺快照入库意图只能进影子匣，并打印拒条；正式入库区与垛位库存零改。"""
    c, store = client
    login_writer(c)
    cert_id = _seed_cert_with_void_seal(store, cert_code="CERT-SHADOW-1")
    before_formal = _formal_count(store)
    yards_before = c.get("/api/mound/yards").json()["items"]

    resp = c.post(
        "/api/mound/stack",
        json={"grade_cert_id": cert_id, "yard_slot": "YK-雨棚-临01", "stacked_ton": 8.0},
    )
    assert resp.status_code == 409

    shadows = c.get("/api/mound/shadow").json()["items"]
    assert len(shadows) == 1
    draft = shadows[0]
    assert draft["mound_status"] == "shadow"
    assert draft["grade_cert_id"] == cert_id
    assert draft["reject_reason"] == "SEAL_SNAPSHOT_MISSING"

    chits = c.get("/api/mound/reject-chits").json()["items"]
    assert len(chits) == 1
    assert chits[0]["chit_code"].startswith("REJECT-")
    assert chits[0]["grade_cert_id"] == cert_id
    assert chits[0]["reason_code"] == "SEAL_SNAPSHOT_MISSING"

    # 正式台账、垛位库存不见影子草案
    formal = c.get("/api/mound/list").json()["items"]
    assert all(m["grade_cert_id"] != cert_id for m in formal)
    yards_after = c.get("/api/mound/yards").json()["items"]
    assert yards_after == yards_before

    audit = store.fetch_all(
        "SELECT action FROM sb_audit_trail WHERE action='stack_rejected_shadow'"
    )
    assert len(audit) == 1
    assert _formal_count(store) == before_formal
    assert _shadow_count(store) == 1


def test_formal_stack_bundles_seal_snapshot_in_one_transaction(client):
    """快照齐套时正式入库须带回封存批号拓印；事务内故障整体回滚，正式零增、影子零增。"""
    c, store = client
    login_writer(c)
    cert_id = _seed_cert_with_sealed_snapshot(store)
    baseline_formal = _formal_count(store)

    ok = c.post(
        "/api/mound/stack",
        json={"grade_cert_id": cert_id, "yard_slot": "YK-东垛-09", "stacked_ton": 6.0},
    )
    assert ok.status_code == 200
    item = ok.json()["item"]
    assert item["mound_status"] == "formal"
    assert item["seal_rubbing_code"] == "SEAL-F09-OK"
    assert item["seal_snapshot_id"] == store.fetch_one(
        "SELECT brine_seal_id FROM sb_crystal_grade WHERE id=?", (cert_id,)
    )["brine_seal_id"]
    assert _formal_count(store) == baseline_formal + 1

    # 故障注入：快照绑定之后、提交之前抛错 —— 同事务必须整体回滚
    cert_id_2 = _seed_cert_with_sealed_snapshot(
        store, seal_code="SEAL-F09-OK2", cert_code="CERT-F09-OK2"
    )
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(
        SaltMoundFlow,
        "_debug_fail_after_snapshot_bound",
        lambda self: (_ for _ in ()).throw(RuntimeError("injected tx failure")),
    )
    try:
        with pytest.raises(RuntimeError):
            SaltMoundFlow(store).stack_into_yard(
                _writer_profile(store), cert_id_2, "YK-东垛-10", 6.0
            )
    finally:
        monkeypatch.undo()

    assert _formal_count(store) == baseline_formal + 1
    assert _shadow_count(store) == 0
    assert store.fetch_one(
        "SELECT id FROM sb_salt_mound WHERE grade_cert_id=?", (cert_id_2,)
    ) is None


def test_persistence_service_cannot_bypass_joint_check(client):
    """盐仓持久服务只见证意图：影子草案不得被任何持久层读法当作正式坨。"""
    c, store = client
    login_writer(c)
    cert_id = _seed_cert_with_void_seal(store, cert_code="CERT-PERSIST-1")
    resp = c.post(
        "/api/mound/stack",
        json={"grade_cert_id": cert_id, "yard_slot": "YK-西垛-03", "stacked_ton": 8.0},
    )
    assert resp.status_code == 409

    flow = SaltMoundFlow(store)
    ledger = flow.list_mounds()
    assert all(m["mound_status"] == "formal" for m in ledger)
    inventory = flow.yard_inventory()
    draft_slot = store.fetch_one(
        "SELECT yard_slot FROM sb_salt_mound WHERE mound_status='shadow' AND grade_cert_id=?",
        (cert_id,),
    )["yard_slot"]
    assert all(row["yard_slot"] != draft_slot for row in inventory)
    # 持久层不存在「直接写正式坨」的公开方法
    assert not hasattr(store, "insert_formal_mound_bypass")


def test_policy_service_refuses_any_missing_snapshot_toggle(client, monkeypatch):
    """盐务规则服务拒绝无快照入库策略：任何配置开关都不得放行。"""
    c, store = client
    login_writer(c)
    cert_id = _seed_cert_with_void_seal(store, cert_code="CERT-TOGGLE-1")
    baseline_formal = _formal_count(store)

    monkeypatch.setenv("SALTBRINE_ALLOW_STACK_WITHOUT_SEAL", "1")
    monkeypatch.setenv("SALTBRINE_SKIP_JOINT_CHECK", "true")
    resp = c.post(
        "/api/mound/stack",
        json={"grade_cert_id": cert_id, "yard_slot": "YK-西垛-04", "stacked_ton": 8.0},
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "SEAL_SNAPSHOT_MISSING"
    assert _formal_count(store) == baseline_formal

    # 规则服务本体不接受放行开关构造参数，也不暴露放行属性
    import inspect

    sig = inspect.signature(BrinePolicy.__init__)
    assert not any("allow" in p.lower() or "skip" in p.lower() or "bypass" in p.lower()
                   for p in sig.parameters)
    policy = SaltMoundFlow(store).policy
    assert not any(k.startswith(("allow_", "skip_", "bypass_")) for k in vars(policy))

    # 规则方法本身对无快照证一律拒
    with pytest.raises(PolicyViolation) as exc:
        BrinePolicy(store).assert_sealed_snapshot_for_mound(cert_id)
    assert exc.value.code == "SEAL_SNAPSHOT_MISSING"


def test_evap_reading_is_never_accepted_as_snapshot_primary_key(client):
    """蒸发旁证条不得当作封存快照主键：联检只认真封存号。"""
    c, store = client
    login_writer(c)
    cert_id = _seed_cert_with_void_seal(store, cert_code="CERT-EVAPKEY-1")
    baseline_formal = _formal_count(store)
    evap_row = store.fetch_one(
        """
        SELECT e.id FROM sb_evap_reading e
        JOIN sb_brine_seal s ON s.evap_reading_id=e.id
        JOIN sb_crystal_grade g ON g.brine_seal_id=s.id WHERE g.id=?
        """,
        (cert_id,),
    )
    # 即便请求伪称蒸发采集号就是快照，服务端不得采信
    resp = c.post(
        "/api/mound/stack",
        json={
            "grade_cert_id": cert_id,
            "yard_slot": "YK-西垛-05",
            "stacked_ton": 8.0,
            "evap_reading_id": evap_row["id"],
        },
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "SEAL_SNAPSHOT_MISSING"
    assert _formal_count(store) == baseline_formal


def test_rubbing_missing_or_mismatch_keeps_roller_gate_closed(client):
    """联检灯色与封存拓印缺一则辊压闸关闭：无拓印/错拓印在同事务内直接拒。"""
    c, store = client
    login_writer(c)
    cert_id = _seed_cert_with_sealed_snapshot(
        store, seal_code="SEAL-RUB-1", cert_code="CERT-RUB-1"
    )
    seal_id = store.fetch_one(
        "SELECT brine_seal_id FROM sb_crystal_grade WHERE id=?", (cert_id,)
    )["brine_seal_id"]
    seal_flow = BrineSealFlow(store)
    with store.transaction(immediate=True) as conn:
        with pytest.raises(PolicyViolation) as no_rub:
            seal_flow.verify_rubbing(conn, seal_id, "")
        assert no_rub.value.code == "SEAL_RUBBING_MISSING"
        with pytest.raises(PolicyViolation) as bad_rub:
            seal_flow.verify_rubbing(conn, seal_id, "SEAL-NEIGH-BORROW")
        assert bad_rub.value.code == "SEAL_RUBBING_MISMATCH"
        conn.rollback()
    # 回滚后正式区零增
    assert store.fetch_one(
        "SELECT id FROM sb_salt_mound WHERE grade_cert_id=?", (cert_id,)
    ) is None


def _writer_profile(store):
    from backend.identity import OperatorProfile

    row = store.fetch_one("SELECT * FROM sb_operator WHERE role='writer'")
    return OperatorProfile(
        id=row["id"], username=row["username"], role=row["role"], display_name=row["display_name"]
    )
