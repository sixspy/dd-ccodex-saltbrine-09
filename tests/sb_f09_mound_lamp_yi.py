"""saltbrine-09 · 乙写法测试：缺联检只许影子堆坨草案，卤度齐套后原子升正。

正确性口径（乙）：
- 联检灯色由服务端按真实封存状态判定，禁止假绿；
- 盐田首页联检灯与堆坨页灯色同源，串色即红；
- 联检铜铃未响三下，扫码枪锁死，强制解锁须留审计；
- 新漆垛号干燥前、雨棚临垛无联检牌、缺签收、歇日计划单无章，辊压闸一律关闭；
- 结晶分级旁证不得代替联检放行；
- 卤度齐套后影子草案原子升正，升正前正式入库区零改。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from conftest import login_writer

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"


def _formal_count(store) -> int:
    return store.fetch_one(
        "SELECT COUNT(*) AS c FROM sb_salt_mound WHERE mound_status='formal'"
    )["c"]


def _seed_cert(store, status: str, *, seal_code: str, cert_code: str, pool: str = "ZF-F09Y") -> int:
    evap_id = store.execute(
        """
        INSERT INTO sb_evap_reading(pool_code, sampled_at, brix_value, surface_temp_c,
            refract_source, operator_name, humidity_source)
        VALUES (?, '2025-12-03T02:00:00Z', 20.0, 28.0, 'manual', '测试', 'manual')
        """,
        (pool,),
    )
    seal_id = store.execute(
        """
        INSERT INTO sb_brine_seal(seal_code, evap_reading_id, sealed_at, sealed_brix, witness, status)
        VALUES (?, ?, '2025-12-03T03:00:00Z', 20.0, '质检·周岚', ?)
        """,
        (seal_code, evap_id, status),
    )
    cert_id = store.execute(
        """
        INSERT INTO sb_crystal_grade(cert_code, brine_seal_id, grade_class, net_ton, moisture_pct,
            issued_at, issuer, qualified, voided)
        VALUES (?, ?, '优级', 7.0, 0.2, '2025-12-03T04:00:00Z', '测试', 1, 0)
        """,
        (cert_code, seal_id),
    )
    return cert_id


def test_mound_page_lamp_must_be_red_when_seal_broken(client):
    """联检灯假绿红号：封存已失效时，堆坨联检灯必须判红，不得误亮。"""
    c, store = client
    login_writer(c)
    cert_id = _seed_cert(store, "void", seal_code="SEAL-LAMP-RED", cert_code="CERT-LAMP-RED")
    c.post(
        "/api/mound/stack",
        json={"grade_cert_id": cert_id, "yard_slot": "YK-歇日-09", "stacked_ton": 7.0},
    )

    lamps = c.get("/api/mound/joint-lamps").json()["items"]
    mine = next(row for row in lamps if row["grade_cert_id"] == cert_id)
    assert mine["lamp"] == "red"
    assert mine["seal_status"] == "void"
    assert mine["bell_rings"] < 3
    assert mine["scanner_locked"] is True
    assert mine["gate_open"] is False


def test_lamp_green_only_when_full_joint_check_passes(client):
    """灯绿只在封存拓印 + 铜铃三响 + 签收 + 新漆干燥 + 计划章齐套时点亮。"""
    c, store = client
    login_writer(c)
    cert_id = _seed_cert(store, "sealed", seal_code="SEAL-LAMP-GRN", cert_code="CERT-LAMP-GRN")

    # 未登记联检前：灯红、铃未响、枪锁
    pre = c.get("/api/mound/joint-lamps").json()["items"]
    pre_row = next(row for row in pre if row["grade_cert_id"] == cert_id)
    assert pre_row["lamp"] == "red"

    reg = c.post(
        "/api/mound/joint-check/register",
        json={
            "grade_cert_id": cert_id,
            "yard_slot": "YK-东垛-11",
            "bell_rings": 3,
            "foreman_signoff": "班长·关堰",
            "paint_dried": True,
            "plan_chop": True,
            "rest_day": True,
        },
    )
    assert reg.status_code == 200
    check_id = reg.json()["item"]["id"]

    post = c.get("/api/mound/joint-lamps").json()["items"]
    row = next(r for r in post if r["grade_cert_id"] == cert_id)
    assert row["lamp"] == "green"
    assert row["bell_rings"] == 3
    assert row["scanner_locked"] is False
    assert row["gate_open"] is True
    assert row["seal_rubbing_code"] == "SEAL-LAMP-GRN"
    assert row["joint_check_id"] == check_id


def test_bell_under_three_rings_keeps_scanner_locked_and_gate_closed(client):
    """联检铜铃未响三下前扫码枪保持锁死；盐仓门禁与铜铃串联，铃不响门禁不放行。"""
    c, store = client
    login_writer(c)
    before_formal = _formal_count(store)
    cert_id = _seed_cert(store, "sealed", seal_code="SEAL-BELL-2", cert_code="CERT-BELL-2")
    reg = c.post(
        "/api/mound/joint-check/register",
        json={
            "grade_cert_id": cert_id,
            "yard_slot": "YK-东垛-12",
            "bell_rings": 2,
            "foreman_signoff": "班长·关堰",
            "paint_dried": True,
            "plan_chop": True,
            "rest_day": True,
        },
    )
    assert reg.status_code == 200
    row = next(
        r for r in c.get("/api/mound/joint-lamps").json()["items"]
        if r["grade_cert_id"] == cert_id
    )
    assert row["lamp"] == "red"
    assert row["scanner_locked"] is True
    assert row["gate_open"] is False

    # 铃未三响直接扫码入库仍被辊压闸拒绝
    resp = c.post(
        "/api/mound/stack",
        json={"grade_cert_id": cert_id, "yard_slot": "YK-东垛-12", "stacked_ton": 7.0},
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "JOINT_BELL_NOT_READY"
    assert _formal_count(store) == before_formal


def test_force_unlock_during_lockdown_must_leave_audit(client):
    """歇日扫码枪锁死期间任何强制解锁须留审计；无理由强制解锁拒绝。"""
    c, store = client
    login_writer(c)
    cert_id = _seed_cert(store, "sealed", seal_code="SEAL-LOCK-1", cert_code="CERT-LOCK-1")
    c.post(
        "/api/mound/joint-check/register",
        json={
            "grade_cert_id": cert_id,
            "yard_slot": "YK-歇日-13",
            "bell_rings": 1,
            "foreman_signoff": "班长·关堰",
            "paint_dried": True,
            "plan_chop": True,
            "rest_day": True,
        },
    )

    no_reason = c.post(
        "/api/mound/scanner/force-unlock",
        json={"grade_cert_id": cert_id, "reason": ""},
    )
    assert no_reason.status_code == 409

    ok = c.post(
        "/api/mound/scanner/force-unlock",
        json={"grade_cert_id": cert_id, "reason": "歇日应急·主管口令复核"},
    )
    assert ok.status_code == 200
    audits = store.fetch_all(
        "SELECT action, detail_json FROM sb_audit_trail WHERE action='scanner_force_unlock'"
    )
    assert len(audits) == 1
    assert "歇日应急" in audits[0]["detail_json"]


def test_homepage_lamp_same_source_as_mound_page(client):
    """盐田首页联检灯与堆坨页灯色须同源：两接口逐行同色，串色即红。"""
    c, store = client
    login_writer(c)
    red_cert = _seed_cert(store, "void", seal_code="SEAL-HOME-R", cert_code="CERT-HOME-R")
    green_cert = _seed_cert(
        store, "sealed", seal_code="SEAL-HOME-G", cert_code="CERT-HOME-G", pool="ZF-F09Z"
    )
    c.post(
        "/api/mound/joint-check/register",
        json={
            "grade_cert_id": green_cert,
            "yard_slot": "YK-东垛-14",
            "bell_rings": 3,
            "foreman_signoff": "班长·关堰",
            "paint_dried": True,
            "plan_chop": True,
            "rest_day": True,
        },
    )

    home = c.get("/api/dashboard/summary").json()["joint_lamps"]
    mound = c.get("/api/mound/joint-lamps").json()["items"]
    by_cert_home = {row["grade_cert_id"]: row["lamp"] for row in home}
    by_cert_mound = {row["grade_cert_id"]: row["lamp"] for row in mound}
    assert by_cert_home == by_cert_mound
    assert by_cert_home[red_cert] == "red"
    assert by_cert_home[green_cert] == "green"

    # 前端两页必须引用同一灯色数据接口，禁止各自硬编码
    index_js = (FRONTEND / "assets" / "app.js").read_text(encoding="utf-8")
    assert index_js.count("/api/mound/joint-lamps") >= 1
    mounds_html = (FRONTEND / "index.html").read_text(encoding="utf-8")
    assert "sb-joint-lamp" in mounds_html
    assert "sb-joint-lamp" in (FRONTEND / "mounds.html").read_text(encoding="utf-8")


def test_wet_paint_blocks_scan_and_dry_marks_are_assertable(client):
    """新漆垛号干燥前不得入库扫码。"""
    c, store = client
    login_writer(c)
    before_formal = _formal_count(store)
    cert_id = _seed_cert(store, "sealed", seal_code="SEAL-PAINT", cert_code="CERT-PAINT")
    c.post(
        "/api/mound/joint-check/register",
        json={
            "grade_cert_id": cert_id,
            "yard_slot": "YK-东垛-15",
            "bell_rings": 3,
            "foreman_signoff": "班长·关堰",
            "paint_dried": False,
            "plan_chop": True,
            "rest_day": False,
        },
    )
    resp = c.post(
        "/api/mound/stack",
        json={"grade_cert_id": cert_id, "yard_slot": "YK-东垛-15", "stacked_ton": 7.0},
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "PAINT_NOT_DRIED"
    assert _formal_count(store) == before_formal


def test_rain_shelter_temp_slot_needs_own_plate_no_borrowed_rubbing(client):
    """雨棚下临时垛位须另挂联检牌，禁借用邻垛拓印；鹿皮巾擦垛印须与封存批号拓印同窗。"""
    c, store = client
    login_writer(c)
    cert_a = _seed_cert(
        store, "sealed", seal_code="SEAL-NEIGH-A", cert_code="CERT-NEIGH-A", pool="ZF-RA"
    )
    cert_b = _seed_cert(
        store, "sealed", seal_code="SEAL-NEIGH-B", cert_code="CERT-NEIGH-B", pool="ZF-RB"
    )
    reg_a = c.post(
        "/api/mound/joint-check/register",
        json={
            "grade_cert_id": cert_a,
            "yard_slot": "YK-雨棚-临A",
            "bell_rings": 3,
            "foreman_signoff": "班长·关堰",
            "paint_dried": True,
            "plan_chop": True,
            "rest_day": False,
        },
    )
    plate_a = reg_a.json()["item"]["plate_code"]
    assert plate_a.startswith("PLATE-")

    # B 想借用 A 的联检牌与拓印 —— 拒
    borrowed = c.post(
        "/api/mound/joint-check/register",
        json={
            "grade_cert_id": cert_b,
            "yard_slot": "YK-雨棚-临B",
            "bell_rings": 3,
            "foreman_signoff": "班长·关堰",
            "paint_dried": True,
            "plan_chop": True,
            "rest_day": False,
            "borrow_plate_code": plate_a,
            "borrow_seal_code": "SEAL-NEIGH-A",
        },
    )
    assert borrowed.status_code == 409
    assert borrowed.json()["detail"]["code"] == "PLATE_BORROW_FORBIDDEN"

    own = c.post(
        "/api/mound/joint-check/register",
        json={
            "grade_cert_id": cert_b,
            "yard_slot": "YK-雨棚-临B",
            "bell_rings": 3,
            "foreman_signoff": "班长·关堰",
            "paint_dried": True,
            "plan_chop": True,
            "rest_day": False,
        },
    )
    assert own.status_code == 200
    assert own.json()["item"]["plate_code"] != plate_a


def test_foreman_signoff_required_before_shift_close(client):
    """班长须在联检牌背面签收时刻，缺签收禁收工（联检登记即拒）。"""
    c, store = client
    login_writer(c)
    cert_id = _seed_cert(store, "sealed", seal_code="SEAL-SIGN", cert_code="CERT-SIGN")
    resp = c.post(
        "/api/mound/joint-check/register",
        json={
            "grade_cert_id": cert_id,
            "yard_slot": "YK-东垛-16",
            "bell_rings": 3,
            "foreman_signoff": "",
            "paint_dried": True,
            "plan_chop": True,
            "rest_day": False,
        },
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "FOREMAN_SIGNOFF_MISSING"


def test_rest_day_plan_needs_joint_chop_else_scanner_locked(client):
    """歇日入库计划单须另盖联检章，无章扫码枪锁死。"""
    c, store = client
    login_writer(c)
    before_formal = _formal_count(store)
    cert_id = _seed_cert(store, "sealed", seal_code="SEAL-CHOP", cert_code="CERT-CHOP")
    c.post(
        "/api/mound/joint-check/register",
        json={
            "grade_cert_id": cert_id,
            "yard_slot": "YK-歇日-17",
            "bell_rings": 3,
            "foreman_signoff": "班长·关堰",
            "paint_dried": True,
            "plan_chop": False,
            "rest_day": True,
        },
    )
    resp = c.post(
        "/api/mound/stack",
        json={"grade_cert_id": cert_id, "yard_slot": "YK-歇日-17", "stacked_ton": 7.0},
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "REST_DAY_PLAN_CHOP_MISSING"
    assert _formal_count(store) == before_formal


def test_shadow_draft_promotes_atomically_after_seal_completed(client):
    """乙口径：缺联检只许影子草案；卤度齐套 + 联检过闸后原子升正，升正前正式零改。"""
    c, store = client
    login_writer(c)
    before_formal = _formal_count(store)
    cert_id = _seed_cert(store, "void", seal_code="SEAL-PROMO-V", cert_code="CERT-PROMO")
    blocked = c.post(
        "/api/mound/stack",
        json={"grade_cert_id": cert_id, "yard_slot": "YK-东垛-18", "stacked_ton": 7.0},
    )
    assert blocked.status_code == 409
    draft = next(
        d for d in c.get("/api/mound/shadow").json()["items"]
        if d["grade_cert_id"] == cert_id
    )
    assert draft["mound_status"] == "shadow"
    assert _formal_count(store) == before_formal

    # 卤度齐套：把快照补封存（新建 sealed 快照并把分级证迁到有效快照）
    new_evap = store.execute(
        """
        INSERT INTO sb_evap_reading(pool_code, sampled_at, brix_value, surface_temp_c,
            refract_source, operator_name, humidity_source)
        VALUES ('ZF-PROMO','2025-12-03T08:00:00Z',22.0,28.0,'manual','测试','manual')
        """
    )
    new_seal = store.execute(
        """
        INSERT INTO sb_brine_seal(seal_code, evap_reading_id, sealed_at, sealed_brix, witness, status)
        VALUES ('SEAL-PROMO-S', ?, '2025-12-03T09:00:00Z', 22.0, '质检·周岚', 'sealed')
        """,
        (new_evap,),
    )
    store.execute(
        "UPDATE sb_crystal_grade SET brine_seal_id=? WHERE id=?",
        (new_seal, cert_id),
    )
    c.post(
        "/api/mound/joint-check/register",
        json={
            "grade_cert_id": cert_id,
            "yard_slot": "YK-东垛-18",
            "bell_rings": 3,
            "foreman_signoff": "班长·关堰",
            "paint_dried": True,
            "plan_chop": True,
            "rest_day": False,
        },
    )

    promoted = c.post(f"/api/mound/shadow/{draft['id']}/promote", json={})
    assert promoted.status_code == 200
    item = promoted.json()["item"]
    assert item["mound_status"] == "formal"
    assert item["seal_rubbing_code"] == "SEAL-PROMO-S"
    assert _formal_count(store) == before_formal + 1
    assert store.fetch_one(
        "SELECT COUNT(*) AS c FROM sb_salt_mound WHERE grade_cert_id=? AND mound_status='shadow'",
        (cert_id,),
    )["c"] == 0


def test_crystal_grade_cannot_substitute_joint_check_pass(client):
    """结晶分级旁证不得代替联检放行入库：分级证再合格也不点亮联检灯。"""
    c, store = client
    login_writer(c)
    cert_id = _seed_cert(store, "void", seal_code="SEAL-CG", cert_code="CERT-CG")
    c.post(
        "/api/mound/stack",
        json={"grade_cert_id": cert_id, "yard_slot": "YK-东垛-19", "stacked_ton": 7.0},
    )
    row = next(
        r for r in c.get("/api/mound/joint-lamps").json()["items"]
        if r["grade_cert_id"] == cert_id
    )
    assert row["lamp"] == "red"
    assert row["cert_qualified"] == 1
    # 结晶分级页不签发任何联检放行凭证：页面与脚本不得出现联检写口
    crystal_html = (FRONTEND / "crystal.html").read_text(encoding="utf-8")
    assert "joint-check" not in crystal_html
    app_js = (FRONTEND / "assets" / "app.js").read_text(encoding="utf-8")
    assert "/api/mound/joint-check/register" not in app_js.split("pageCrystal")[1].split("async function pageMounds")[0]


def test_evaporate_page_is_read_only_no_mound_write_path():
    """蒸发采集页本枪不作写口：页面无堆坨/联检写入口，只作卤度旁证。"""
    html = (FRONTEND / "evaporate.html").read_text(encoding="utf-8")
    assert "mound" not in html.lower()
    assert "joint" not in html.lower()
