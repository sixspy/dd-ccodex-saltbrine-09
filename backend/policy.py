"""晒卤业务不变量校验。"""
from __future__ import annotations

from typing import Any, Dict, Optional

from backend.bindings import StoreBindingMixin
from backend.store import SaltbrineStore

GRADE_MOISTURE_CAP = 0.35
MIN_BRIX_FOR_SEAL = 18.0
MIN_STACK_TON = 0.5
JOINT_BELL_REQUIRED_RINGS = 3


class PolicyViolation(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def as_dict(self) -> Dict[str, str]:
        return {"code": self.code, "message": self.message}


class BrinePolicy(StoreBindingMixin):
    def __init__(self, store: Optional[SaltbrineStore] = None) -> None:
        super().__init__(store)

    def assert_evap_exists(self, evap_id: int) -> Dict[str, Any]:
        row = self.store.fetch_one("SELECT * FROM sb_evap_reading WHERE id=?", (evap_id,))
        if not row:
            raise PolicyViolation("EVAP_MISSING", "蒸发池卤度采集记录不存在")
        return row

    def assert_sealed_for_grade(self, brine_seal_id: int) -> Dict[str, Any]:
        seal = self.store.fetch_one("SELECT * FROM sb_brine_seal WHERE id=?", (brine_seal_id,))
        if not seal:
            raise PolicyViolation("SEAL_MISSING", "卤度快照不存在")
        if seal["status"] != "sealed":
            raise PolicyViolation("SEAL_NOT_SEALED", "未封存卤度快照禁止出正式分级证")
        prior = self.store.fetch_one(
            """
            SELECT id FROM sb_crystal_grade
            WHERE brine_seal_id=? AND voided=0
            """,
            (brine_seal_id,),
        )
        if prior:
            raise PolicyViolation("GRADE_DUP", "该封存快照已关联未作废分级证")
        return seal

    def assert_grade_qualified_for_stack(self, cert_id: int) -> Dict[str, Any]:
        cert = self.store.fetch_one("SELECT * FROM sb_crystal_grade WHERE id=?", (cert_id,))
        if not cert:
            raise PolicyViolation("CERT_MISSING", "分级证不存在")
        if cert["voided"]:
            raise PolicyViolation("CERT_VOID", "分级证已作废")
        if not cert["qualified"]:
            raise PolicyViolation("CERT_NOT_QUALIFIED", "未合格正式分级证禁止堆坨入库")
        return cert

    def assert_grade_qualified_for_ship(self, cert_id: int) -> Dict[str, Any]:
        cert = self.assert_grade_qualified_for_stack(cert_id)
        seal = self.store.fetch_one(
            "SELECT status FROM sb_brine_seal WHERE id=?",
            (cert["brine_seal_id"],),
        )
        if not seal or seal["status"] != "sealed":
            raise PolicyViolation("SEAL_BROKEN", "分级证关联快照未封存，禁止发运")
        return cert

    def evaluate_grade_quality(self, moisture_pct: float, net_ton: float, grade_class: str) -> bool:
        if net_ton < MIN_STACK_TON:
            return False
        if moisture_pct > GRADE_MOISTURE_CAP:
            return False
        allowed = {"优级", "一级", "工业盐", "副产盐"}
        if grade_class not in allowed:
            return False
        return True

    def can_seal_brix(self, brix: float) -> bool:
        return brix >= MIN_BRIX_FOR_SEAL

    def mound_remain_ok(self, mound_id: int, ship_ton: float) -> Dict[str, Any]:
        mound = self.store.fetch_one("SELECT * FROM sb_salt_mound WHERE id=?", (mound_id,))
        if not mound:
            raise PolicyViolation("MOUND_MISSING", "堆坨不存在")
        if ship_ton <= 0:
            raise PolicyViolation("SHIP_ZERO", "发运吨数须大于零")
        if ship_ton > mound["remain_ton"] + 1e-6:
            raise PolicyViolation("SHIP_OVER", "发运吨数超过坨内余盐")
        return mound

    def tide_salinity_monotone(self, start: float, end: float) -> None:
        if end < start:
            raise PolicyViolation("TIDE_SALINITY", "纳潮结束后盐度不应低于起始盐度")

    def evap_brix_range(self, brix: float) -> None:
        if brix < 0 or brix > 42:
            raise PolicyViolation("BRIX_RANGE", "卤度读数超出合理量程")

    def link_tide_to_evap(self, tide_id: Optional[int], pool_code: str) -> None:
        if tide_id is None:
            return
        tide = self.store.fetch_one("SELECT pond_code FROM sb_tide_ledger WHERE id=?", (tide_id,))
        if not tide:
            raise PolicyViolation("TIDE_LINK", "关联纳潮账不存在")
        if not pool_code.startswith(tide["pond_code"][:2]):
            raise PolicyViolation("TIDE_LINK", "蒸发池编码与纳潮池区段不匹配")

    # ---- saltbrine-09：堆坨入库缺封存卤度联检（甲/乙口径共用裁决）----

    def assert_sealed_snapshot_for_mound(self, cert_id: int) -> Dict[str, Any]:
        """堆坨正式入库前，分级证必须绑定一张 sealed 封存快照；拒绝任何开关放行。"""
        cert = self.store.fetch_one(
            "SELECT id, brine_seal_id FROM sb_crystal_grade WHERE id=? AND voided=0",
            (cert_id,),
        )
        if not cert:
            raise PolicyViolation("CERT_MISSING", "分级证不存在")
        seal = self.store.fetch_one(
            "SELECT id, seal_code, status FROM sb_brine_seal WHERE id=?",
            (cert["brine_seal_id"],),
        )
        if not seal or seal["status"] != "sealed":
            raise PolicyViolation(
                "SEAL_SNAPSHOT_MISSING",
                "缺封存卤度快照，禁止堆坨正式入库；入库意图仅进影子匣并打印拒条",
            )
        return seal

    def latest_joint_check(self, cert_id: int) -> Optional[Dict[str, Any]]:
        return self.store.fetch_one(
            "SELECT * FROM sb_joint_check WHERE grade_cert_id=? ORDER BY id DESC LIMIT 1",
            (cert_id,),
        )

    def evaluate_joint_check(self, check: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """联检灯裁决：灯色、铜铃、扫码枪、门禁同源计算，禁止单点假绿。"""
        reasons = []
        if not check:
            return {
                "lamp": "red",
                "bell_rings": 0,
                "scanner_locked": True,
                "gate_open": False,
                "reasons": ["JOINT_CHECK_MISSING"],
            }
        bell_ok = int(check["bell_rings"]) >= JOINT_BELL_REQUIRED_RINGS
        if not bell_ok:
            reasons.append("JOINT_BELL_NOT_READY")
        if not check["foreman_signoff"]:
            reasons.append("FOREMAN_SIGNOFF_MISSING")
        if not check["paint_dried"]:
            reasons.append("PAINT_NOT_DRIED")
        if check["rest_day"] and not check["plan_chop"]:
            reasons.append("REST_DAY_PLAN_CHOP_MISSING")
        lamp = "green" if not reasons else "red"
        return {
            "lamp": lamp,
            "bell_rings": int(check["bell_rings"]),
            "scanner_locked": not bell_ok,
            "gate_open": bell_ok,
            "reasons": reasons,
        }