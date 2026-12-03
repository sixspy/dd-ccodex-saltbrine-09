"""卤度快照封存。"""
from __future__ import annotations

import secrets
import sqlite3
from typing import Any, Dict, List, Optional

from backend.identity import OperatorProfile
from backend.policy import BrinePolicy, PolicyViolation
from backend.bindings import StoreBindingMixin
from backend.store import SaltbrineStore


def _gen_seal_code() -> str:
    return "SEAL-" + secrets.token_hex(4).upper()


def _gen_chit_code() -> str:
    return "REJECT-" + secrets.token_hex(4).upper()


def _gen_plate_code() -> str:
    return "PLATE-" + secrets.token_hex(4).upper()


class BrineSealFlow(StoreBindingMixin):
    def __init__(self, store: Optional[SaltbrineStore] = None, policy: Optional[BrinePolicy] = None) -> None:
        super().__init__(store)
        self._policy_override = policy

    @property
    def policy(self) -> BrinePolicy:
        if self._policy_override is not None:
            return self._policy_override
        return BrinePolicy(self.store)

    def list_seals(self, limit: int = 60) -> List[Dict[str, Any]]:
        return self.store.fetch_all(
            """
            SELECT s.*, e.pool_code, e.brix_value AS sampled_brix
            FROM sb_brine_seal s
            JOIN sb_evap_reading e ON e.id=s.evap_reading_id
            ORDER BY s.sealed_at DESC LIMIT ?
            """,
            (limit,),
        )

    def get_seal(self, seal_id: int) -> Optional[Dict[str, Any]]:
        return self.store.fetch_one(
            """
            SELECT s.*, e.pool_code, e.sampled_at
            FROM sb_brine_seal s
            JOIN sb_evap_reading e ON e.id=s.evap_reading_id
            WHERE s.id=?
            """,
            (seal_id,),
        )

    def seal_reading(self, actor: OperatorProfile, evap_reading_id: int, witness: str) -> Dict[str, Any]:
        evap = self.policy.assert_evap_exists(evap_reading_id)
        if not self.policy.can_seal_brix(evap["brix_value"]):
            raise PolicyViolation("BRIX_LOW", "卤度未达封存门槛，禁止封存快照")
        existing = self.store.fetch_one(
            """
            SELECT id FROM sb_brine_seal
            WHERE evap_reading_id=? AND status='sealed'
            """,
            (evap_reading_id,),
        )
        if existing:
            raise PolicyViolation("SEAL_EXISTS", "该采集记录已有封存快照")
        code = _gen_seal_code()
        sealed_at = self.store.now_iso()
        sid = self.store.execute(
            """
            INSERT INTO sb_brine_seal(
                seal_code, evap_reading_id, sealed_at, sealed_brix, witness, status
            ) VALUES (?,?,?,?,?, 'sealed')
            """,
            (code, evap_reading_id, sealed_at, evap["brix_value"], witness or actor.display_name),
        )
        self.store.audit(
            "brine_seal",
            "brine_seal",
            sid,
            actor.username,
            {"seal_code": code, "brix": evap["brix_value"]},
        )
        return self.get_seal(sid) or {}

    def void_seal(self, actor: OperatorProfile, seal_id: int, reason: str) -> Dict[str, Any]:
        seal = self.get_seal(seal_id)
        if not seal:
            raise PolicyViolation("SEAL_MISSING", "快照不存在")
        if seal["status"] != "sealed":
            raise PolicyViolation("SEAL_VOID", "快照已作废")
        grade = self.store.fetch_one(
            "SELECT id FROM sb_crystal_grade WHERE brine_seal_id=? AND voided=0",
            (seal_id,),
        )
        if grade:
            raise PolicyViolation("SEAL_HAS_GRADE", "已关联分级证，禁止作废封存")
        self.store.execute(
            "UPDATE sb_brine_seal SET status='void' WHERE id=?",
            (seal_id,),
        )
        self.store.audit(
            "void_seal",
            "brine_seal",
            seal_id,
            actor.username,
            {"reason": reason},
        )
        return self.get_seal(seal_id) or {}

    # ---- saltbrine-09：封存卤度快照与堆坨正式入库同事务绑定 ----

    def bind_snapshot_to_mound(
        self,
        conn: sqlite3.Connection,
        cert_id: int,
    ) -> Dict[str, Any]:
        """在堆坨入库事务内绑定封存快照；缺快照抛 SEAL_SNAPSHOT_MISSING，整笔回滚。

        只认真封存号（sb_brine_seal.id / seal_code），蒸发采集旁证号不得作为主键。
        """
        row = conn.execute(
            """
            SELECT s.id AS seal_id, s.seal_code, s.status
            FROM sb_crystal_grade g
            JOIN sb_brine_seal s ON s.id = g.brine_seal_id
            WHERE g.id = ? AND g.voided = 0
            """,
            (cert_id,),
        ).fetchone()
        seal = dict(row) if row else None
        if not seal or seal["status"] != "sealed":
            raise PolicyViolation(
                "SEAL_SNAPSHOT_MISSING",
                "缺封存卤度快照，禁止堆坨正式入库；入库意图仅进影子匣并打印拒条",
            )
        return seal

    def verify_rubbing(self, conn: sqlite3.Connection, seal_id: int, rubbing_code: str) -> None:
        """鹿皮巾擦垛印须与封存批号拓印同窗：拓印缺失或不符即拒，辊压闸保持关闭。"""
        if not rubbing_code:
            raise PolicyViolation("SEAL_RUBBING_MISSING", "无封存批号拓印不得辊压")
        row = conn.execute(
            "SELECT seal_code FROM sb_brine_seal WHERE id=?",
            (seal_id,),
        ).fetchone()
        if not row or row["seal_code"] != rubbing_code:
            raise PolicyViolation(
                "SEAL_RUBBING_MISMATCH",
                "封存批号拓印与快照不符，禁止借用邻垛拓印",
            )

    def print_reject_chit(
        self,
        actor: OperatorProfile,
        cert_id: int,
        yard_slot: str,
        violation: PolicyViolation,
    ) -> Dict[str, Any]:
        """缺快照（或缺联检）入库意图落影子匣时同步打印拒条。"""
        chit_code = _gen_chit_code()
        printed_at = self.store.now_iso()
        cid = self.store.execute(
            """
            INSERT INTO sb_reject_chit(
                chit_code, grade_cert_id, yard_slot, reason_code, reason_message,
                printed_at, actor
            ) VALUES (?,?,?,?,?,?,?)
            """,
            (
                chit_code,
                cert_id,
                yard_slot,
                violation.code,
                violation.message,
                printed_at,
                actor.username,
            ),
        )
        self.store.audit(
            "print_reject_chit",
            "reject_chit",
            cid,
            actor.username,
            {"chit_code": chit_code, "reason": violation.code},
        )
        return self.store.fetch_one("SELECT * FROM sb_reject_chit WHERE id=?", (cid,)) or {}

    def list_reject_chits(self, limit: int = 60) -> List[Dict[str, Any]]:
        return self.store.fetch_all(
            "SELECT * FROM sb_reject_chit ORDER BY id DESC LIMIT ?",
            (limit,),
        )

    def new_plate_code(self) -> str:
        return _gen_plate_code()