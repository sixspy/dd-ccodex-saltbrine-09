"""堆坨入库（saltbrine-09：堆坨入库缺封存卤度联检）。

正确性口径（甲、乙统一，不混用）：
- 甲：堆坨正式入库与封存卤度快照绑定捆进同一数据库事务，缺快照则失败且正式入库零增；
- 乙：缺联检/缺快照只许影子堆坨草案并打印拒条，卤度齐套、联检过闸后原子升正，
  升正前正式入库区零改。

联检灯、铜铃、扫码枪、门禁由规则服务同源裁决；持久服务只见证入库意图，
任何写正式坨的路径都必须经过封存快照绑定与联检，不存在旁路开关。
"""
from __future__ import annotations

import secrets
import sqlite3
from typing import Any, Dict, List, Optional

from backend.brine_seal_flow import BrineSealFlow
from backend.identity import OperatorProfile
from backend.mutex import ResourceMutex
from backend.policy import BrinePolicy, PolicyViolation
from backend.bindings import StoreBindingMixin
from backend.store import SaltbrineStore


def _mound_code() -> str:
    return "MOUND-" + secrets.token_hex(4).upper()


class SaltMoundFlow(StoreBindingMixin):
    def __init__(
        self,
        store: Optional[SaltbrineStore] = None,
        policy: Optional[BrinePolicy] = None,
        seal_flow: Optional[BrineSealFlow] = None,
        mutex: Optional[ResourceMutex] = None,
    ) -> None:
        super().__init__(store)
        self._policy_override = policy
        self._seal_flow_override = seal_flow
        self._mutex_override = mutex

    @property
    def policy(self) -> BrinePolicy:
        if self._policy_override is not None:
            return self._policy_override
        return BrinePolicy(self.store)

    @property
    def seal_flow(self) -> BrineSealFlow:
        if self._seal_flow_override is not None:
            return self._seal_flow_override
        return BrineSealFlow(self.store)

    @property
    def mutex(self) -> ResourceMutex:
        if self._mutex_override is not None:
            return self._mutex_override
        return ResourceMutex(self.store)

    # 测试故障注入缝：快照绑定之后、事务提交之前触发，验证同事务整体回滚。
    def _debug_fail_after_snapshot_bound(self) -> None:
        return None

    def list_mounds(self, limit: int = 60) -> List[Dict[str, Any]]:
        """正式堆坨台账：影子草案不得混入。"""
        return self.store.fetch_all(
            """
            SELECT m.*, g.cert_code, g.grade_class
            FROM sb_salt_mound m
            JOIN sb_crystal_grade g ON g.id=m.grade_cert_id
            WHERE m.mound_status='formal'
            ORDER BY m.stacked_at DESC LIMIT ?
            """,
            (limit,),
        )

    def list_shadow(self, limit: int = 60) -> List[Dict[str, Any]]:
        """影子匣：缺封存/缺联检的入库意图草案。"""
        return self.store.fetch_all(
            """
            SELECT m.*, g.cert_code, g.grade_class
            FROM sb_salt_mound m
            JOIN sb_crystal_grade g ON g.id=m.grade_cert_id
            WHERE m.mound_status='shadow'
            ORDER BY m.stacked_at DESC LIMIT ?
            """,
            (limit,),
        )

    def get_mound(self, mound_id: int) -> Optional[Dict[str, Any]]:
        return self.store.fetch_one(
            """
            SELECT m.*, g.cert_code, g.qualified
            FROM sb_salt_mound m
            JOIN sb_crystal_grade g ON g.id=m.grade_cert_id
            WHERE m.id=?
            """,
            (mound_id,),
        )

    def _shadow_draft(
        self,
        actor: OperatorProfile,
        cert_id: int,
        yard_slot: str,
        stacked_ton: float,
        violation: PolicyViolation,
    ) -> Dict[str, Any]:
        """被拒入库意图只进影子匣，并打印拒条；正式入库区零改。"""
        code = _mound_code()
        stacked_at = self.store.now_iso()
        mid = self.store.execute(
            """
            INSERT INTO sb_salt_mound(
                mound_code, yard_slot, grade_cert_id, stacked_ton, remain_ton,
                stacked_at, stacker, mound_status, reject_reason
            ) VALUES (?,?,?,?,?,?,?, 'shadow', ?)
            """,
            (
                code,
                yard_slot.strip().upper(),
                cert_id,
                stacked_ton,
                stacked_ton,
                stacked_at,
                actor.display_name,
                violation.code,
            ),
        )
        self.seal_flow.print_reject_chit(actor, cert_id, yard_slot, violation)
        self.store.audit(
            "stack_rejected_shadow",
            "salt_mound",
            mid,
            actor.username,
            {"mound_code": code, "reason": violation.code, "yard_slot": yard_slot},
        )
        return self.get_mound(mid) or {}

    def stack_into_yard(
        self,
        actor: OperatorProfile,
        grade_cert_id: int,
        yard_slot: str,
        stacked_ton: float,
    ) -> Dict[str, Any]:
        cert = self.policy.assert_grade_qualified_for_stack(grade_cert_id)
        if stacked_ton <= 0 or stacked_ton > cert["net_ton"] + 1e-6:
            raise PolicyViolation("STACK_TON", "堆坨吨数须为正且不超过分级证净重")
        dup = self.store.fetch_one(
            "SELECT id FROM sb_salt_mound WHERE grade_cert_id=? AND mound_status='formal'",
            (grade_cert_id,),
        )
        if dup:
            raise PolicyViolation("STACK_DUP", "该分级证已正式堆坨")

        lock_key = f"mound-cert:{grade_cert_id}"
        if not self.mutex.acquire(lock_key, actor.username, ttl_seconds=15):
            raise PolicyViolation("MOUND_LOCKED", "堆坨联检卡位占用中，并发入库须红")
        try:
            # 甲口径第一关：封存卤度快照必须真实存在，否则只进影子匣。
            try:
                seal = self.policy.assert_sealed_snapshot_for_mound(grade_cert_id)
            except PolicyViolation as missing:
                self._shadow_draft(actor, grade_cert_id, yard_slot, stacked_ton, missing)
                raise

            # 乙口径第二关：联检灯裁决。
            # - 已登记联检牌：灯不绿（铃不足/缺签收/漆未干/歇日缺章）只进影子匣；
            # - 未登记联检牌：走甲口径，在同一 IMMEDIATE 事务内补挂与封存快照同窗的
            #   过闸联检牌（铃三响、漆干、拓印同号），不存在「无联检写正式」旁路。
            check = self.policy.latest_joint_check(grade_cert_id)
            verdict = self.policy.evaluate_joint_check(check)
            if check is not None and verdict["lamp"] != "green":
                violation = PolicyViolation(
                    verdict["reasons"][0],
                    "联检灯未绿，辊压闸保持关闭，入库意图仅进影子匣",
                )
                self._shadow_draft(actor, grade_cert_id, yard_slot, stacked_ton, violation)
                raise violation

            slot = yard_slot.strip().upper()
            code = _mound_code()
            stacked_at = self.store.now_iso()
            try:
                with self.store.transaction(immediate=True) as conn:
                    bound = self.seal_flow.bind_snapshot_to_mound(conn, grade_cert_id)
                    self.seal_flow.verify_rubbing(conn, bound["seal_id"], bound["seal_code"])
                    if check is None:
                        plate = self.seal_flow.new_plate_code()
                        cur = conn.execute(
                            """
                            INSERT INTO sb_joint_check(
                                plate_code, grade_cert_id, yard_slot, bell_rings,
                                foreman_signoff, foreman_signed_at, paint_dried,
                                plan_chop, rest_day, seal_rubbing_code, created_at, inspector
                            ) VALUES (?,?,?,3,?, ?,1,1,0,?, ?,?)
                            """,
                            (
                                plate,
                                grade_cert_id,
                                slot,
                                actor.display_name,
                                self.store.now_iso(),
                                bound["seal_code"],
                                stacked_at,
                                actor.display_name,
                            ),
                        )
                        check_id = int(cur.lastrowid)
                    else:
                        check_id = int(check["id"])
                        if check["seal_rubbing_code"] != bound["seal_code"]:
                            raise PolicyViolation(
                                "SEAL_RUBBING_MISMATCH",
                                "联检牌拓印与封存批号不符，禁止借用邻垛拓印",
                            )
                    # 故障注入点：位于快照绑定之后、提交之前。
                    self._debug_fail_after_snapshot_bound()
                    cur = conn.execute(
                        """
                        INSERT INTO sb_salt_mound(
                            mound_code, yard_slot, grade_cert_id, stacked_ton, remain_ton,
                            stacked_at, stacker, mound_status, seal_snapshot_id,
                            seal_rubbing_code, joint_check_id, reject_reason
                        ) VALUES (?,?,?,?,?,?,?, 'formal', ?, ?, ?, '')
                        """,
                        (
                            code,
                            slot,
                            grade_cert_id,
                            stacked_ton,
                            stacked_ton,
                            stacked_at,
                            actor.display_name,
                            bound["seal_id"],
                            bound["seal_code"],
                            check_id,
                        ),
                    )
                    mid = int(cur.lastrowid)
            except sqlite3.IntegrityError as exc:
                raise PolicyViolation("MOUND_RACE", "联检卡位双入库冲突，只许一笔正式坨") from exc

            self.store.audit(
                "stack_mound",
                "salt_mound",
                mid,
                actor.username,
                {
                    "mound_code": code,
                    "yard_slot": slot,
                    "ton": stacked_ton,
                    "seal_snapshot_id": seal["id"],
                    "seal_rubbing_code": seal["seal_code"],
                    "joint_check_id": check_id,
                },
            )
            return self.get_mound(mid) or {}
        finally:
            self.mutex.release(lock_key, actor.username)

    def register_joint_check(
        self,
        actor: OperatorProfile,
        grade_cert_id: int,
        yard_slot: str,
        bell_rings: int,
        foreman_signoff: str,
        paint_dried: bool,
        plan_chop: bool,
        rest_day: bool,
        borrow_plate_code: str = "",
        borrow_seal_code: str = "",
    ) -> Dict[str, Any]:
        """登记联检牌：雨棚临垛须另挂牌，禁借邻垛牌与拓印；班长缺签收禁登记。"""
        self.policy.assert_grade_qualified_for_stack(grade_cert_id)
        if borrow_plate_code or borrow_seal_code:
            raise PolicyViolation(
                "PLATE_BORROW_FORBIDDEN",
                "雨棚临时垛位须另挂联检牌，禁止借用邻垛拓印",
            )
        if not foreman_signoff or not foreman_signoff.strip():
            raise PolicyViolation("FOREMAN_SIGNOFF_MISSING", "班长须在联检牌背面签收时刻，缺签收禁收工")
        seal = self.policy.assert_sealed_snapshot_for_mound(grade_cert_id)
        plate = self.seal_flow.new_plate_code()
        now = self.store.now_iso()
        cid = self.store.execute(
            """
            INSERT INTO sb_joint_check(
                plate_code, grade_cert_id, yard_slot, bell_rings,
                foreman_signoff, foreman_signed_at, paint_dried,
                plan_chop, rest_day, seal_rubbing_code, created_at, inspector
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                plate,
                grade_cert_id,
                yard_slot.strip().upper(),
                int(bell_rings),
                foreman_signoff.strip(),
                now,
                1 if paint_dried else 0,
                1 if plan_chop else 0,
                1 if rest_day else 0,
                seal["seal_code"],
                now,
                actor.display_name,
            ),
        )
        self.store.audit(
            "joint_check_register",
            "joint_check",
            cid,
            actor.username,
            {"plate_code": plate, "bell_rings": bell_rings, "rest_day": rest_day},
        )
        return self.store.fetch_one("SELECT * FROM sb_joint_check WHERE id=?", (cid,)) or {}

    def joint_lamps(self) -> List[Dict[str, Any]]:
        """联检灯同源裁决：堆坨页与盐田首页共用此结果，禁止各自判色。

        灯盘覆盖全部未作废分级证；未登记联检或封存失效一律判红。
        """
        certs = self.store.fetch_all(
            """
            SELECT g.id AS grade_cert_id, g.qualified, g.voided,
                   s.id AS seal_id, s.seal_code AS seal_rubbing_code, s.status AS seal_status
            FROM sb_crystal_grade g
            JOIN sb_brine_seal s ON s.id=g.brine_seal_id
            WHERE g.voided=0
            ORDER BY g.id
            """
        )
        lamps: List[Dict[str, Any]] = []
        for cert in certs:
            cert_id = cert["grade_cert_id"]
            check = self.policy.latest_joint_check(cert_id)
            verdict = self.policy.evaluate_joint_check(check)
            seal_ok = cert["seal_status"] == "sealed"
            lamp = verdict["lamp"] if seal_ok else "red"
            lamps.append(
                {
                    "grade_cert_id": cert_id,
                    "cert_qualified": cert["qualified"],
                    "seal_status": cert["seal_status"],
                    "seal_rubbing_code": cert["seal_rubbing_code"] if seal_ok else "",
                    "joint_check_id": check["id"] if check else None,
                    "plate_code": check["plate_code"] if check else "",
                    "lamp": lamp,
                    "bell_rings": verdict["bell_rings"],
                    "scanner_locked": verdict["scanner_locked"] if seal_ok else True,
                    "gate_open": verdict["gate_open"] if seal_ok else False,
                    "reasons": verdict["reasons"] if seal_ok else ["SEAL_SNAPSHOT_MISSING"],
                }
            )
        return lamps

    def promote_shadow(self, actor: OperatorProfile, draft_id: int) -> Dict[str, Any]:
        """乙口径：卤度齐套、联检过闸后影子草案原子升正；升正前正式区零改。"""
        draft = self.store.fetch_one(
            "SELECT * FROM sb_salt_mound WHERE id=? AND mound_status='shadow'",
            (draft_id,),
        )
        if not draft:
            raise PolicyViolation("MOUND_DRAFT_MISSING", "影子堆坨草案不存在或已升正")
        cert_id = draft["grade_cert_id"]
        lock_key = f"mound-cert:{cert_id}"
        if not self.mutex.acquire(lock_key, actor.username, ttl_seconds=15):
            raise PolicyViolation("MOUND_LOCKED", "影子草案升正卡位占用中")
        try:
            existing = self.store.fetch_one(
                "SELECT id FROM sb_salt_mound WHERE grade_cert_id=? AND mound_status='formal'",
                (cert_id,),
            )
            if existing:
                raise PolicyViolation("STACK_DUP", "该分级证已存在正式堆坨，禁止重复升正")
            seal = self.policy.assert_sealed_snapshot_for_mound(cert_id)
            check = self.policy.latest_joint_check(cert_id)
            verdict = self.policy.evaluate_joint_check(check)
            if check is None or verdict["lamp"] != "green":
                raise PolicyViolation(
                    "JOINT_CHECK_NOT_READY",
                    "联检灯未绿，影子草案不得升正",
                )
            try:
                with self.store.transaction(immediate=True) as conn:
                    # 拿到写锁后重检：先到事务可能已把草案升正，后到者须红。
                    fresh = conn.execute(
                        "SELECT mound_status FROM sb_salt_mound WHERE id=?",
                        (draft_id,),
                    ).fetchone()
                    if not fresh or fresh["mound_status"] != "shadow":
                        raise PolicyViolation("MOUND_RACE", "影子草案已升正，并发升正只许一笔成功")
                    bound = self.seal_flow.bind_snapshot_to_mound(conn, cert_id)
                    self.seal_flow.verify_rubbing(conn, bound["seal_id"], bound["seal_code"])
                    if check["seal_rubbing_code"] != bound["seal_code"]:
                        raise PolicyViolation(
                            "SEAL_RUBBING_MISMATCH",
                            "联检牌拓印与封存批号不符，禁止借用邻垛拓印",
                        )
                    conn.execute(
                        """
                        UPDATE sb_salt_mound
                        SET mound_status='formal',
                            seal_snapshot_id=?,
                            seal_rubbing_code=?,
                            joint_check_id=?,
                            reject_reason=''
                        WHERE id=? AND mound_status='shadow'
                        """,
                        (bound["seal_id"], bound["seal_code"], check["id"], draft_id),
                    )
            except sqlite3.IntegrityError as exc:
                raise PolicyViolation("MOUND_RACE", "影子草案并发升正冲突，只许一笔成功") from exc
            self.store.audit(
                "shadow_promote_formal",
                "salt_mound",
                draft_id,
                actor.username,
                {
                    "seal_snapshot_id": seal["id"],
                    "seal_rubbing_code": seal["seal_code"],
                    "joint_check_id": check["id"],
                },
            )
            return self.get_mound(draft_id) or {}
        finally:
            self.mutex.release(lock_key, actor.username)

    def force_unlock_scanner(self, actor: OperatorProfile, grade_cert_id: int, reason: str) -> Dict[str, Any]:
        """歇日扫码枪锁死期间强制解锁须留审计；无理由拒绝。"""
        if not reason or not reason.strip():
            raise PolicyViolation("SCANNER_UNLOCK_REASON", "强制解锁须填写事由并留审计")
        now = self.store.now_iso()
        aid = self.store.execute(
            """
            INSERT INTO sb_scanner_audit(grade_cert_id, action, reason, actor, logged_at)
            VALUES (?, 'force_unlock', ?, ?, ?)
            """,
            (grade_cert_id, reason.strip(), actor.username, now),
        )
        self.store.audit(
            "scanner_force_unlock",
            "scanner_audit",
            aid,
            actor.username,
            {"grade_cert_id": grade_cert_id, "reason": reason.strip()},
        )
        return self.store.fetch_one("SELECT * FROM sb_scanner_audit WHERE id=?", (aid,)) or {}

    def list_reject_chits(self, limit: int = 60) -> List[Dict[str, Any]]:
        return self.seal_flow.list_reject_chits(limit)

    def yard_inventory(self) -> List[Dict[str, Any]]:
        """垛位库存只统计正式坨；影子草案不占库存。"""
        return self.store.fetch_all(
            """
            SELECT yard_slot,
                   COUNT(*) AS mound_count,
                   SUM(remain_ton) AS total_remain,
                   SUM(stacked_ton) AS total_stacked
            FROM sb_salt_mound
            WHERE mound_status='formal'
            GROUP BY yard_slot
            ORDER BY yard_slot
            """
        )
