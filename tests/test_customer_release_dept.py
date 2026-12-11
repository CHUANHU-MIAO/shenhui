"""D66 归属部门与主负责人同源（公共池客户不得有 dept_id）。

V1.3 口径
---------
* §5.1（:520-521）：公共客户在被认领形成归属之前，仅开放企业名称与所在地区；
  换句话说「公共池 = 无归属」，没有主负责人，也没有归属部门。
* R3-3（:511、:662）：``owner_id`` 表达归属、``dept_id`` 表达归属部门，二者在
  移交时**同事务更新**。
* 表 5-2 / 状态机（``domain.customer_pool.ALLOWED_TRANSITIONS``）：``private →
  locked`` 与 ``locked → private`` 都非法，锁定只能是「公共池内的子状态」，
  因此 locked 同样无归属。

问题（D66）
-----------
释放只清 ``owner_id`` / ``owner_name``，保留 ``dept_id``。于是库里出现「无主
负责人却有归属部门」的行，且 ``can_edit_customer`` 的经理分支按 ``dept_id``
匹配 → 原部门经理仍能编辑公共池客户（D63 已在中央堵住，但字段仍不自洽）。

本文件钉住的四条不变量
----------------------
1. ``release`` / ``batch_release``：``owner_id`` / ``owner_name`` / ``dept_id``
   三者一起清；原部门保留在 ``customer_transfers.from_dept_id``（审计不丢）；
   阶段 / 地区等主数据不被释放动作改写。
2. ``approve_claim``：归属部门只取**认领人**所在部门，不继承客户旧 ``dept_id``
   （历史残留行也不能被"洗白"成有效归属）。
3. ``transfer`` / ``batch_transfer``：归属部门无条件取接收人部门（R3-3），
   接收人没有部门时归属部门为空，而不是沿用原部门。
4. ``unlock``：回到公共池即无归属，历史残留的 ``dept_id`` 一并清掉。

用独立 PostgreSQL 库 runtime_d66_release（D25：setup_env 硬赋值 DATA_DIR 并清污染变量）。
"""
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_d66_release")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from domain import customer as rules  # noqa: E402
from domain import customer_pool as pool_rules  # noqa: E402
from extensions import db  # noqa: E402
from models import (Customer, CustomerClaim, CustomerCoOwner, CustomerFollowup,  # noqa: E402
                    CustomerTransfer, Dept, Role, User, set_setting)
from services import customer_transfer_service as flow  # noqa: E402
from utils.context_factory import build_permission_context  # noqa: E402
from utils.customer_scope import can_edit_customer, customer_query  # noqa: E402

NO = "D66-"


class ReleaseDeptBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        cls._ctx = cls.app.app_context()
        cls._ctx.push()
        try:
            init_db()
            cls._seed()
        except Exception:
            db.session.remove()
            cls._ctx.pop()
            raise

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        cls._ctx.pop()

    # ------------------------------------------------------------ 夹具
    @classmethod
    def _dept(cls, name, sort):
        row = Dept.query.filter_by(name=name).first()
        if not row:
            row = Dept(name=name, sort=sort)
            db.session.add(row)
            db.session.commit()
        return row

    @classmethod
    def _role(cls, name):
        row = Role.query.filter_by(name=name).first()
        if not row:
            row = Role(name=name)
            db.session.add(row)
            db.session.commit()
        return row

    @classmethod
    def _user(cls, username, name, role, dept, mgr=False):
        row = User.query.filter_by(username=username).first()
        if not row:
            row = User(username=username, password_hash="x")
            db.session.add(row)
        row.real_name = name
        row.role_id = role.id
        row.dept_id = dept.id if dept else None
        row.is_dept_manager = mgr
        row.status = "启用"
        row.must_change_password = False
        db.session.commit()
        return row

    @classmethod
    def _seed(cls):
        # 销售部门白名单留空 = 不限制（本文件只验证归属维度，不验证条线白名单）
        set_setting("crm_sales_depts", "")
        cls._clean()
        db.session.commit()

        staff_role = cls._role(NO + "员工")
        mgr_role = cls._role("部门经理")
        gm_role = cls._role("总经理")
        cls.dept_a = cls._dept(NO + "销售一部", 71)
        cls.dept_b = cls._dept(NO + "销售二部", 72)

        cls.u_staff_a = cls._user("d66_staff_a", NO + "员工甲", staff_role, cls.dept_a)
        cls.u_staff_b = cls._user("d66_staff_b", NO + "员工乙", staff_role, cls.dept_b)
        # 无部门员工：验证「接收人没有部门时归属部门为空，而不是沿用原部门」
        cls.u_staff_nodept = cls._user("d66_staff_nodept", NO + "员工无部门",
                                       staff_role, None)
        cls.u_manager_a = cls._user("d66_manager_a", NO + "经理甲", mgr_role,
                                    cls.dept_a, mgr=True)
        cls.u_gm = cls._user("d66_gm", NO + "总经理", gm_role, cls.dept_a)

    @classmethod
    def _clean(cls):
        ids = [c.id for c in Customer.query.filter(
            Customer.customer_no.like(NO + "%")).all()]
        if ids:
            CustomerClaim.query.filter(
                CustomerClaim.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerCoOwner.query.filter(
                CustomerCoOwner.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerTransfer.query.filter(
                CustomerTransfer.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerFollowup.query.filter(
                CustomerFollowup.customer_id.in_(ids)).delete(synchronize_session=False)
            Customer.query.filter(Customer.id.in_(ids)).delete(synchronize_session=False)
        db.session.commit()

    def setUp(self):
        db.session.rollback()
        self._clean()

    # ------------------------------------------------------------ 助手
    def user(self, attr):
        return db.session.get(User, getattr(self, attr).id)

    def customer(self, no, name, *, owner=None, dept=None, status=None,
                 stage=rules.STAGE_DEFAULT, region="华东", release_reason=None):
        """按 no 幂等建档；``dept`` 不传时跟 ``owner`` 走（无 owner 即无部门）。"""
        row = Customer.query.filter_by(customer_no=NO + no).first()
        if not row:
            row = Customer(customer_no=NO + no, name=name, std_name=name)
            db.session.add(row)
            db.session.flush()
        owner = db.session.get(User, owner.id) if owner is not None else None
        row.name = name
        row.std_name = name
        row.stage = stage
        row.region = region
        row.pool_status = status or (
            pool_rules.PUBLIC if owner is None else pool_rules.PRIVATE)
        row.owner_id = owner.id if owner else None
        row.owner_name = owner.real_name if owner else None
        if row.pool_status == pool_rules.PRIVATE:
            row.dept_id = dept.id if dept is not None else (
                owner.dept_id if owner else None)
        else:
            row.dept_id = None
        row.release_reason = release_reason
        row.claim_status = pool_rules.CLAIM_STATUS_NONE
        db.session.commit()
        fresh = db.session.get(Customer, row.id)
        if owner is not None:
            _ = fresh.owner  # 预加载关系，避免 release 后懒加载触发过早 autoflush。
        return fresh

    def release(self, customer, **kwargs):
        """调用释放服务前重新预加载 owner，避免前一次 commit 使其过期。"""
        fresh = db.session.get(Customer, customer.id)
        _ = fresh.owner
        return flow.release(fresh, **kwargs)

    def fresh(self, cid):
        db.session.expire_all()
        return db.session.get(Customer, cid)

    def transfers(self, cid, action=None):
        db.session.expire_all()
        query = CustomerTransfer.query.filter_by(customer_id=cid)
        if action is not None:
            query = query.filter_by(action=action)
        return query.order_by(CustomerTransfer.id).all()

    def visible_ids(self, user, *, include_public=False):
        db.session.expire_all()
        query = customer_query(build_permission_context(user),
                                include_public=include_public)
        return {row.id for row in query.all()}


# ---------------------------------------------------------------- 1. 释放

class TestReleaseClearsDept(ReleaseDeptBase):
    """验证项 1：释放后公共池客户没有归属人，也没有归属部门。"""

    def test_01_release_clears_owner_and_dept_keeps_audit(self):
        staff_a = self.user("u_staff_a")
        c = self.customer("R001", NO + "释放测试客户", owner=staff_a,
                          stage=rules.STAGE_INTENT)
        self.assertEqual(c.dept_id, self.dept_a.id, "前置：私有客户带归属部门")

        self.release(c, actor=staff_a, reason="LONG_NO_DEAL", note="D66 释放")
        fresh = self.fresh(c.id)

        self.assertIsNone(fresh.owner_id, "释放必须清主负责人")
        self.assertIsNone(fresh.owner_name, "释放必须清主负责人姓名")
        self.assertIsNone(fresh.dept_id, "D66：释放必须清归属部门，否则原部门经理仍能匹配")
        self.assertEqual(fresh.pool_status, pool_rules.PUBLIC)
        self.assertEqual(fresh.release_reason, "LONG_NO_DEAL")
        # 释放只动归属与池状态，不改主数据（阶段 / 地区必须保持）
        self.assertEqual(fresh.stage, rules.STAGE_INTENT, "释放不得改写阶段")
        self.assertEqual(fresh.region, "华东", "释放不得改写地区")

        logs = self.transfers(c.id, flow.ACTION_RELEASE)
        self.assertEqual(len(logs), 1, "释放必须写一条归属流水")
        log = logs[0]
        self.assertEqual(log.from_dept_id, self.dept_a.id,
                         "原归属部门必须保留在流水里（审计不丢）")
        self.assertIsNone(log.to_dept_id, "释放后的归属部门为空")
        self.assertEqual(log.from_user_id, staff_a.id)
        self.assertIsNone(log.to_user_id)
        self.assertEqual(log.reason, "LONG_NO_DEAL")

    def test_02_released_customer_leaves_manager_scope(self):
        """释放后原部门经理的私有客户列表不再包含它（按 dept_id 匹配的入口）。"""
        staff_a = self.user("u_staff_a")
        manager_a = self.user("u_manager_a")
        c = self.customer("R002", NO + "释放后范围客户", owner=staff_a)
        self.assertIn(c.id, self.visible_ids(manager_a),
                      "前置：私有客户在本部门经理范围内")

        self.release(c, actor=staff_a, reason="GIVE_UP")
        self.assertNotIn(c.id, self.visible_ids(manager_a),
                         "D66：释放后 dept_id 为空，本部门经理不得再按部门命中")
        # 仍在公共池脱敏列表里（销售条线可见）——释放不等于隐藏
        self.assertIn(c.id, self.visible_ids(manager_a, include_public=True),
                      "释放只是去掉归属，客户仍应出现在公共池")
        self.assertFalse(can_edit_customer(self.fresh(c.id),
                                           build_permission_context(manager_a)),
                         "原部门经理不得编辑公共池客户（D63 中央守卫）")

    def test_03_batch_release_clears_dept_for_every_row(self):
        staff_a = self.user("u_staff_a")
        gm = self.user("u_gm")
        first = self.customer("R003", NO + "批量释放甲", owner=staff_a)
        second = self.customer("R004", NO + "批量释放乙", owner=staff_a)
        moved = flow.batch_release(staff_a, actor=gm, reason="CAPACITY",
                                   note="D66 批量释放")
        self.assertEqual(moved, 2)

        for c in (first, second):
            fresh = self.fresh(c.id)
            self.assertEqual(fresh.pool_status, pool_rules.PUBLIC)
            self.assertIsNone(fresh.owner_id)
            self.assertIsNone(fresh.dept_id, "批量释放同样必须清 dept_id")
            logs = self.transfers(c.id, flow.ACTION_RELEASE)
            self.assertEqual(len(logs), 1)
            self.assertEqual(logs[0].from_dept_id, self.dept_a.id,
                             "批量释放的原部门必须进流水")


# ---------------------------------------------------------------- 2. 认领

class TestClaimDeptFollowsClaimant(ReleaseDeptBase):
    """验证项 2：认领审批通过的归属部门只取认领人部门。"""

    def _public_customer(self, no, name):
        """按 D66 语义创建无归属部门的公共池客户。"""
        return self.customer(no, name, status=pool_rules.PUBLIC,
                             release_reason="OTHER")

    def test_04_approval_takes_claimant_dept(self):
        gm = self.user("u_gm")
        staff_b = self.user("u_staff_b")
        c = self._public_customer("C001", NO + "认领归属客户")

        claim_row = flow.claim(c, staff_b, actor=staff_b, reason="测试认领理由", followup_plan="测试跟进计划")
        self.assertEqual(claim_row.status, "pending")
        flow.approve_claim(claim_row, True, actor=gm)

        fresh = self.fresh(c.id)
        self.assertEqual(fresh.pool_status, pool_rules.PRIVATE)
        self.assertEqual(fresh.owner_id, staff_b.id)
        self.assertEqual(fresh.dept_id, self.dept_b.id,
                         "归属部门必须跟认领人所在部门一致")
        # R3-3/§2.6：归属变更要留痕，且流水里要能看到落到哪个部门
        log = self.transfers(c.id, flow.ACTION_CLAIM)[-1]
        self.assertEqual(log.to_user_id, staff_b.id)
        self.assertEqual(log.to_dept_id, self.dept_b.id,
                         "认领通过的流水必须记录归属部门（D66 补强）")

    def test_05_approval_does_not_invent_dept_for_nodept_claimant(self):
        """公共池客户无部门；认领人无部门时也不能凭空继承部门。"""
        gm = self.user("u_gm")
        nodept = self.user("u_staff_nodept")
        c = self._public_customer("C002", NO + "认领无部门客户")

        claim_row = flow.claim(c, nodept, actor=nodept, reason="测试认领理由", followup_plan="测试跟进计划")
        flow.approve_claim(claim_row, True, actor=gm)

        fresh = self.fresh(c.id)
        self.assertEqual(fresh.owner_id, nodept.id)
        self.assertIsNone(fresh.dept_id,
                          "认领人没有部门时归属部门必须为空，不得沿用原 dept_id")
        self.assertNotIn(fresh.id, self.visible_ids(self.user("u_manager_a")),
                         "原部门经理不得因残留 dept_id 命中该客户")

    def test_06_rejected_claim_keeps_customer_unowned(self):
        gm = self.user("u_gm")
        staff_b = self.user("u_staff_b")
        c = self._public_customer("C003", NO + "认领驳回客户")
        claim_row = flow.claim(c, staff_b, actor=staff_b, reason="测试认领理由", followup_plan="测试跟进计划")
        flow.approve_claim(claim_row, False, actor=gm, opinion="条件不符")

        fresh = self.fresh(c.id)
        self.assertEqual(fresh.pool_status, pool_rules.PUBLIC)
        self.assertIsNone(fresh.owner_id)
        self.assertEqual(fresh.claim_status, pool_rules.CLAIM_STATUS_NONE)
        # 驳回只回滚认领态，不改写任何归属字段（含 dept_id）——
        # 这条约束保证「驳回」不会被误当成「释放」而清掉私有客户的部门。
        self.assertIsNone(fresh.dept_id,
                          "公共池客户驳回后仍保持无归属部门")


# ---------------------------------------------------------------- 3. 移交

class TestTransferDeptFollowsReceiver(ReleaseDeptBase):
    """验证项 3：移交后归属部门 == 接收人部门（R3-3，同事务更新）。"""

    def test_07_transfer_updates_dept_to_receiver(self):
        staff_a = self.user("u_staff_a")
        staff_b = self.user("u_staff_b")
        c = self.customer("T001", NO + "跨部门移交客户", owner=staff_a)

        flow.transfer(c, staff_b, actor=self.user("u_gm"), reason="OTHER",
                      note="D66 移交")
        fresh = self.fresh(c.id)
        self.assertEqual(fresh.owner_id, staff_b.id)
        self.assertEqual(fresh.dept_id, self.dept_b.id,
                         "移交后归属部门必须与接收人部门一致")

        log = self.transfers(c.id, flow.ACTION_TRANSFER)[0]
        self.assertEqual(log.from_dept_id, self.dept_a.id)
        self.assertEqual(log.to_dept_id, self.dept_b.id)

    def test_08_transfer_to_deptless_receiver_clears_dept(self):
        """接收人没有部门：归属部门为空（最小可见），不得沿用原部门。"""
        staff_a = self.user("u_staff_a")
        nodept = self.user("u_staff_nodept")
        c = self.customer("T002", NO + "移交无部门接收人", owner=staff_a)

        flow.transfer(c, nodept, actor=self.user("u_gm"), reason="OTHER",
                      note="D66 无部门接收人")
        fresh = self.fresh(c.id)
        self.assertEqual(fresh.owner_id, nodept.id)
        self.assertIsNone(fresh.dept_id,
                          "R3-3：归属部门必须取接收人部门（空则为空），不得沿用原部门")
        self.assertNotIn(fresh.id, self.visible_ids(self.user("u_manager_a")),
                         "原部门经理不得再看到已移交出去的客户")

        log = self.transfers(c.id, flow.ACTION_TRANSFER)[0]
        self.assertIsNone(log.to_dept_id)

    def test_09_batch_transfer_to_deptless_receiver_clears_dept(self):
        staff_a = self.user("u_staff_a")
        nodept = self.user("u_staff_nodept")
        first = self.customer("T003", NO + "批量移交甲", owner=staff_a)
        second = self.customer("T004", NO + "批量移交乙", owner=staff_a)

        moved = flow.batch_transfer(staff_a, nodept, actor=self.user("u_gm"),
                                    note="D66 离职批量移交")
        self.assertEqual(moved, 2)
        for c in (first, second):
            fresh = self.fresh(c.id)
            self.assertEqual(fresh.owner_id, nodept.id)
            self.assertIsNone(fresh.dept_id,
                              "批量移交同口径：归属部门取接收人部门")


# ---------------------------------------------------------------- 4. 解锁

class TestUnlockKeepsNoDept(ReleaseDeptBase):
    """验证项 4：locked → public 必须保持「无归属」。"""

    def test_10_unlock_keeps_no_dept(self):
        gm = self.user("u_gm")
        c = self.customer("U001", NO + "历史锁定客户",
                          status=pool_rules.LOCKED)
        self.assertIsNone(self.fresh(c.id).dept_id, "前置：锁定客户无部门")

        flow.unlock(c, actor=gm, reason="OTHER")
        fresh = self.fresh(c.id)
        self.assertEqual(fresh.pool_status, pool_rules.PUBLIC)
        self.assertIsNone(fresh.dept_id,
                          "解锁回公共池即无归属，历史残留 dept_id 必须清掉")
        self.assertNotIn(fresh.id, self.visible_ids(self.user("u_manager_a")),
                         "解锁后原部门经理不得按残留 dept_id 命中")
        self.assertIn(fresh.id, self.visible_ids(self.user("u_manager_a"),
                                                 include_public=True))


class TestLockAndHandoverKeepInvariant(ReleaseDeptBase):
    """验证项 5：其余会把非私有客户写一遍的路径也不得留下 dept_id。"""

    def test_11_lock_keeps_no_dept(self):
        """锁定是公共池的子状态：锁定客户保持无归属部门。"""
        gm = self.user("u_gm")
        c = self.customer("L001", NO + "锁定前无部门客户",
                          status=pool_rules.PUBLIC)
        self.assertIsNone(self.fresh(c.id).dept_id, "前置：公共池客户无部门")

        flow.lock(c, actor=gm, reason="RISK")
        fresh = self.fresh(c.id)
        self.assertEqual(fresh.pool_status, pool_rules.LOCKED)
        self.assertIsNone(fresh.dept_id, "锁定客户同样无归属，不得带 dept_id")

    def test_12_handover_customers_scope_ignores_non_private_rows(self):
        """离职交接的客户分支只动私有客户，不能把 public 脏行改成新部门。"""
        from services import handover_service

        staff_a = self.user("u_staff_a")
        staff_b = self.user("u_staff_b")
        private = self.customer("H001", NO + "交接私有客户", owner=staff_a)
        # 造一条「public 但仍挂 owner」的非私有行（dept_id 按库约束为空）
        dirty = Customer(customer_no=NO + "H002", name=NO + "交接脏行",
                         std_name=NO + "交接脏行", owner_id=staff_a.id,
                         owner_name=staff_a.real_name,
                         dept_id=None,
                         pool_status=pool_rules.PUBLIC)
        db.session.add(dirty)
        db.session.commit()
        dirty_id = dirty.id

        moved = handover_service.apply(staff_a, staff_b,
                                       ["customers"], actor=self.user("u_gm"))
        self.assertEqual(moved["customers"], 1, "只应交接真正的私有客户")

        fresh_private = self.fresh(private.id)
        self.assertEqual(fresh_private.owner_id, staff_b.id)
        self.assertEqual(fresh_private.dept_id, self.dept_b.id)
        dirty_fresh = self.fresh(dirty_id)
        self.assertEqual(dirty_fresh.owner_id, staff_a.id,
                         "非私有脏行不得被交接")
        self.assertIsNone(dirty_fresh.dept_id,
                          "非私有客户不得带归属部门")


if __name__ == "__main__":
    unittest.main(verbosity=2)
