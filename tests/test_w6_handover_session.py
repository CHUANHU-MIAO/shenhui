"""W6-A 离职会话失效与交接闭环（R6-1~R6-8、D72/D74/D75/D76/D46）。

覆盖：
1. 会话立即失效（R6-1/D72）：登录后被冻结/停用 → 旧 cookie 下次请求即失效；恢复后可再登录
2. 冻结/恢复三态与快照（R6-8/D74）：恢复时角色与授权点按冻结前快照复原
3. 待交接清单（R6-2/R6-6）：按阶段价值排序，优先展示协办人并标注协办人数
4. 一键批量移交（R6-3/D75）：逐条校验接收人在职与数据范围，失败条目单列原因，成功条目已落库
5. 批量释放（R6-4）：统一原因、逐条记录与逐条结果
6. 协办人离职（R6-5/D76）：只解除协作并通知主负责人，不写归属流水
7. 交接清单快照（R6-7）：批次内生成，部门经理确认归档
8. D46：handover_service.apply 改归属必须写 customer_transfers

独立库 runtime_w6_handover。
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_w6_handover")
import os  # noqa: E402

sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from config import DEPT_MANAGER, GENERAL_MANAGER, STAFF, SUPER_ADMIN  # noqa: E402
from domain import customer_pool as pool_rules  # noqa: E402
from extensions import db  # noqa: E402
from models import (  # noqa: E402
    Customer, CustomerCoOwner, CustomerTransfer, Dept, NotificationLog,
    PermissionGrant, Role, User, HandoverBatch, HandoverBatchItem,
    USER_STATUS_ACTIVE, USER_STATUS_DISABLED, USER_STATUS_FROZEN,
)
from services import customer_coowner_service as coowners  # noqa: E402
from services import customer_transfer_service as flow  # noqa: E402
from services import handover_service  # noqa: E402
from services import people_ops_service as people  # noqa: E402

NO = "W6-"


class W6Base(unittest.TestCase):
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

    @classmethod
    def _role(cls, name):
        row = Role.query.filter_by(name=name).first()
        if not row:
            row = Role(name=name)
            db.session.add(row)
            db.session.commit()
        return row

    @classmethod
    def _dept(cls, name, sort):
        row = Dept.query.filter_by(name=name).first()
        if not row:
            row = Dept(name=name, sort=sort)
            db.session.add(row)
            db.session.commit()
        return row

    @classmethod
    def _user(cls, username, name, role, dept, password="pw123456"):
        row = User.query.filter_by(username=username).first()
        if not row:
            row = User(username=username, real_name=name, password_hash="x")
            db.session.add(row)
        row.real_name = name
        row.role_id = role.id
        row.dept_id = dept.id if dept else None
        row.status = USER_STATUS_ACTIVE
        row.must_change_password = False
        row.set_password(password)
        db.session.commit()
        return row

    @classmethod
    def _seed(cls):
        from models import set_setting
        set_setting("crm_sales_depts", "")
        db.session.commit()
        cls.staff_role = cls._role(STAFF)
        cls.mgr_role = cls._role(DEPT_MANAGER)
        cls.gm_role = cls._role(GENERAL_MANAGER)
        cls.super_role = cls._role(SUPER_ADMIN)
        cls.dept_a = cls._dept(NO + "销售一部", 81)
        cls.dept_b = cls._dept(NO + "销售二部", 82)

        cls.u_staff_a = cls._user("w6_staff_a", NO + "员工甲", cls.staff_role, cls.dept_a)
        cls.u_staff_b = cls._user("w6_staff_b", NO + "员工乙", cls.staff_role, cls.dept_a)
        cls.u_staff_c = cls._user("w6_staff_c", NO + "员工丙", cls.staff_role, cls.dept_b)
        cls.u_mgr_a = cls._user("w6_mgr_a", NO + "经理甲", cls.mgr_role, cls.dept_a)
        cls.u_mgr_b = cls._user("w6_mgr_b", NO + "经理乙", cls.mgr_role, cls.dept_b)
        cls.u_gm = cls._user("w6_gm", NO + "总经理", cls.gm_role, cls.dept_a)
        cls.u_super = cls._user("w6_super", NO + "超管", cls.super_role, cls.dept_a)

        cls.ids = {
            "staff_a": cls.u_staff_a.id, "staff_b": cls.u_staff_b.id,
            "staff_c": cls.u_staff_c.id, "mgr_a": cls.u_mgr_a.id,
            "mgr_b": cls.u_mgr_b.id, "gm": cls.u_gm.id, "super": cls.u_super.id,
        }
        cls.dept_a_id, cls.dept_b_id = cls.dept_a.id, cls.dept_b.id

    def setUp(self):
        db.session.rollback()
        self._clear_login_cache()
        self._clean()
        self._reset_users()

    def _reset_users(self):
        """把种子账号复位到初始状态（防止上一个用例的冻结/改角色/授权污染）。"""
        spec = {
            "staff_a": (self.staff_role.id, self.dept_a_id),
            "staff_b": (self.staff_role.id, self.dept_a_id),
            "staff_c": (self.staff_role.id, self.dept_b_id),
            "mgr_a": (self.mgr_role.id, self.dept_a_id),
            "mgr_b": (self.mgr_role.id, self.dept_b_id),
            "gm": (self.gm_role.id, self.dept_a_id),
            "super": (self.super_role.id, self.dept_a_id),
        }
        for key, (role_id, dept_id) in spec.items():
            u = self.user(key)
            u.role_id = role_id
            u.dept_id = dept_id
            u.status = USER_STATUS_ACTIVE
            u.frozen_role_id = None
            u.frozen_dept_id = None
            u.frozen_grants = None
            u.frozen_at = None
        PermissionGrant.query.filter(
            PermissionGrant.subject_type == "user",
            PermissionGrant.subject_id.in_(list(self.ids.values())),
        ).delete(synchronize_session=False)
        db.session.commit()

    def _clean(self):
        # 顺序：先删引用 customers 的子表（批次明细 / 协办 / 流水），再删客户，
        # 否则 handover_batch_items.customer_id 的外键会挡住删除。
        HandoverBatchItem.query.delete(synchronize_session=False)
        HandoverBatch.query.delete(synchronize_session=False)
        ids = [c.id for c in Customer.query.filter(
            Customer.customer_no.like(NO + "%")).all()]
        if ids:
            CustomerCoOwner.query.filter(
                CustomerCoOwner.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerTransfer.query.filter(
                CustomerTransfer.customer_id.in_(ids)).delete(synchronize_session=False)
            Customer.query.filter(Customer.id.in_(ids)).delete(synchronize_session=False)
        NotificationLog.query.filter(
            NotificationLog.object_id.like(NO + "%")).delete(synchronize_session=False)
        db.session.commit()

    # ------------------------------------------------------------ 助手
    def user(self, key):
        return db.session.get(User, self.ids[key])

    def make_customer(self, no, name, owner=None, *, stage="线索", dept=None,
                      pool_status=pool_rules.PRIVATE):
        row = Customer.query.filter_by(customer_no=NO + no).first()
        if not row:
            row = Customer(customer_no=NO + no, name=name, std_name=name)
            db.session.add(row)
        row.name = name
        row.std_name = name
        row.stage = stage
        row.pool_status = pool_status
        row.owner_id = owner.id if owner else None
        row.owner_name = owner.real_name if owner else None
        row.dept_id = (dept.id if dept is not None
                       else (owner.dept_id if owner else None))
        db.session.commit()
        return db.session.get(Customer, row.id)

    def transfers(self, cid):
        db.session.expire_all()
        return CustomerTransfer.query.filter_by(customer_id=cid).count()

    def fresh(self, cid):
        db.session.expire_all()
        return db.session.get(Customer, cid)

    def login(self, key, password="pw123456"):
        from flask import g
        g.pop("_login_user", None)
        client = self.app.test_client()
        resp = client.post("/login", data={"username": self.user(key).username,
                                           "password": password})
        return client, resp

    def _clear_login_cache(self):
        """本文件长驻一个 app context，Flask-Login 会把当前用户缓存在 ``g`` 上；
        跨请求复用同一 app context 时必须清掉，否则 ``load_user`` 不再被调用
        （会话失效用例的关键）。与 test_customer_coowner 的 _login 同法。"""
        from flask import g
        g.pop("_login_user", None)

    def get(self, client, path):
        """每次请求前清掉 Flask-Login 的用户缓存，保证 load_user 真的被调用。"""
        self._clear_login_cache()
        return client.get(path)

    def post(self, client, path, data=None):
        self._clear_login_cache()
        return client.post(path, data=data or {})


# ---------------------------------------------------------------- 1. 会话失效

class TestSessionInvalidation(W6Base):
    """R6-1 / D72：停用/冻结后已登录 cookie 立即失效。"""

    def test_01_login_then_freeze_kills_live_session(self):
        client, resp = self.login("staff_a")
        self.assertEqual(resp.status_code, 302, "登录成功应 302（跳工作台）")
        self.assertEqual(self.get(client, "/workbench").status_code, 200, "登录后首页可访问")

        people.freeze_user(self.user("staff_a"), "tester", reason="离职处置")
        # 旧 cookie 仍在，但下一次请求即被判为匿名（302 到登录页）
        after = self.get(client, "/workbench")
        self.assertEqual(after.status_code, 302, "冻结后已登录会话必须立即失效")
        self.assertIn("/login", after.headers.get("Location", ""))

    def test_02_disable_kills_live_session(self):
        client, _ = self.login("staff_b")
        self.assertEqual(self.get(client, "/workbench").status_code, 200)
        people.disable_user(self.user("staff_b"), "tester", reason="停用")
        after = self.get(client, "/workbench")
        self.assertEqual(after.status_code, 302, "停用后会话必须立即失效")

    def test_03_restore_allows_login_again(self):
        people.freeze_user(self.user("staff_a"), "tester")
        with self.app.test_client() as c:
            r = self.post(c, "/login", {"username": "w6_staff_a", "password": "pw123456"})
            self.assertEqual(r.status_code, 200, "冻结期间登录被拒（重渲染登录页）")
        people.restore_user(self.user("staff_a"), "tester")
        client, resp = self.login("staff_a")
        self.assertEqual(resp.status_code, 302, "恢复后可再次登录")

    def test_04_status_change_bumps_session_epoch(self):
        u = self.user("staff_a")
        before = int(u.session_epoch or 0)
        u.status = USER_STATUS_FROZEN
        db.session.commit()
        self.assertEqual(self.user("staff_a").session_epoch, before + 1,
                         "状态变更必须自增会话纪元")

    def test_05_frozen_cannot_login(self):
        people.freeze_user(self.user("staff_c"), "tester")
        with self.app.test_client() as c:
            r = self.post(c, "/login", {"username": "w6_staff_c", "password": "pw123456"})
            self.assertEqual(r.status_code, 200)


# ---------------------------------------------------------------- 2. 冻结/恢复快照

class TestFreezeRestoreSnapshot(W6Base):
    """R6-8 / D74：恢复时角色与授权按冻结前快照复原。"""

    def test_01_restore_recovers_role_dept_and_grants(self):
        user = self.user("staff_a")
        original_role = user.role_id
        original_dept = user.dept_id
        # 冻结前给一条个人授权点
        db.session.add(PermissionGrant(
            subject_type="user", subject_id=user.id,
            permission_code="customer.export", enabled=True))
        db.session.commit()

        people.freeze_user(user, "tester")
        frozen = self.user("staff_a")
        self.assertEqual(frozen.frozen_role_id, original_role)
        self.assertEqual(frozen.frozen_dept_id, original_dept)
        self.assertIn("customer.export", frozen.frozen_grants or "")

        # 冻结期间被改角色/部门（模拟同步或误操作）
        frozen.role_id = self.mgr_role.id
        frozen.dept_id = self.dept_b_id
        db.session.commit()

        people.restore_user(self.user("staff_a"), "tester")
        restored = self.user("staff_a")
        self.assertEqual(restored.status, USER_STATUS_ACTIVE)
        self.assertEqual(restored.role_id, original_role, "角色按快照复原")
        self.assertEqual(restored.dept_id, original_dept, "部门按快照复原")
        grant = PermissionGrant.query.filter_by(
            subject_type="user", subject_id=restored.id,
            permission_code="customer.export").first()
        self.assertTrue(grant.enabled, "冻结前授权点恢复启用")
        self.assertIsNone(restored.frozen_role_id, "快照已消费清空")

    def test_02_restore_rejects_non_frozen(self):
        with self.assertRaises(people.ValidationError):
            people.restore_user(self.user("staff_b"), "tester")

    def test_03_freeze_is_idempotent(self):
        u = self.user("staff_a")
        people.freeze_user(u, "tester")
        epoch = self.user("staff_a").session_epoch
        people.freeze_user(self.user("staff_a"), "tester")
        self.assertEqual(self.user("staff_a").session_epoch, epoch,
                         "重复冻结不重复自增")


# ---------------------------------------------------------------- 3. 待交接清单

class TestHandoverCandidates(W6Base):
    """R6-2 / R6-6：按价值与阶段排序，优先展示协办人并标注协办人数。"""

    def test_01_sorted_by_stage_value_and_shows_coowners(self):
        staff_a = self.user("staff_a")
        lead = self.make_customer("C001", NO + "线索客户", owner=staff_a, stage="线索")
        deal = self.make_customer("C002", NO + "成交客户", owner=staff_a, stage="成交")
        intent = self.make_customer("C003", NO + "意向客户", owner=staff_a, stage="意向")
        # 给成交客户加一个协办人（经理甲）
        coowners.add_coowner(deal, self.user("mgr_a"), actor=self.user("gm"))

        items = handover_service.handover_candidates(self.user("staff_a"))
        order = [it["customer"].customer_no for it in items]
        self.assertEqual(order[:3], [NO + "C002", NO + "C003", NO + "C001"],
                         "成交 > 意向 > 线索（R6-2 阶段价值排序）")
        by_no = {it["customer"].customer_no: it for it in items}
        self.assertEqual(by_no[NO + "C002"]["coowner_count"], 1)
        self.assertIn(NO + "经理甲", by_no[NO + "C002"]["coowner_names"])
        self.assertEqual(by_no[NO + "C001"]["coowner_count"], 0)

    def test_02_only_private_alive_customers(self):
        staff_a = self.user("staff_a")
        self.make_customer("D001", NO + "私有客户", owner=staff_a)
        public = self.make_customer("D002", NO + "公共池客户", pool_status=pool_rules.PUBLIC)
        self.assertIsNone(public.owner_id)
        items = handover_service.handover_candidates(self.user("staff_a"))
        nos = [it["customer"].customer_no for it in items]
        self.assertIn(NO + "D001", nos)
        self.assertNotIn(NO + "D002", nos)


# ---------------------------------------------------------------- 4. 批量移交逐条

class TestBatchTransferDetailed(W6Base):
    """R6-3 / D75：逐条校验，失败单列原因，成功条目已落库。"""

    def test_01_mixed_success_and_failure(self):
        staff_a = self.user("staff_a")
        receiver = self.user("staff_b")  # 同部门员工，可接收
        self.make_customer("T001", NO + "可移交甲", owner=staff_a)
        self.make_customer("T002", NO + "可移交乙", owner=staff_a)
        # 一条「跨部门」客户：归属部门是二部 → 接收人（一部员工）范围不含 → 失败
        cross = self.make_customer("T003", NO + "跨部门客户", owner=staff_a,
                                   dept=self._dept(NO + "销售二部", 82))

        # PK-07（E1）：发起人用自己的数据范围做整批预检。这里要验证的是
        # 「接收人范围不含某条 → 该条失败、其余成功」，所以发起人改用总经理
        # （范围覆盖跨部门客户），避免整批被发起人范围提前拒绝。
        outcome = flow.batch_transfer_detailed(self.user("staff_a"), receiver,
                                               actor=self.user("gm"))
        self.assertEqual(outcome.ok_count, 2, "同部门两条成功")
        self.assertEqual(outcome.fail_count, 1, "跨部门一条失败")
        # 成功条目已落库
        self.assertEqual(self.fresh(
            Customer.query.filter_by(customer_no=NO + "T001").one().id).owner_id,
            receiver.id)
        # 失败条目单列原因
        fail = outcome.failures[0]
        self.assertEqual(fail.customer_no, NO + "T003")
        self.assertIn("数据范围", fail.reason)
        # 失败客户归属不变
        self.assertEqual(self.fresh(cross.id).owner_id, staff_a.id)

    def test_02_receiver_not_active_all_fail(self):
        staff_a = self.user("staff_a")
        self.make_customer("U001", NO + "待移交", owner=staff_a)
        receiver = self.user("staff_c")
        receiver.status = USER_STATUS_FROZEN
        db.session.commit()
        outcome = flow.batch_transfer_detailed(
            self.user("staff_a"), self.user("staff_c"), actor=self.user("gm"))
        self.assertEqual(outcome.ok_count, 0)
        self.assertEqual(outcome.fail_count, 1)
        self.assertIn("非启用", outcome.failures[0].reason)

    def test_03_success_entries_write_flow(self):
        staff_a = self.user("staff_a")
        c = self.make_customer("V001", NO + "移交流水客户", owner=staff_a)
        flow.batch_transfer_detailed(self.user("staff_a"), self.user("staff_b"),
                                     actor=self.user("mgr_a"))
        self.assertEqual(self.transfers(c.id), 1, "成功条目必须写归属流水（R3-3）")

    def test_04_batch_transfer_wrapper_returns_count(self):
        staff_a = self.user("staff_a")
        self.make_customer("W001", NO + "兼容甲", owner=staff_a)
        self.make_customer("W002", NO + "兼容乙", owner=staff_a)
        n = flow.batch_transfer(self.user("staff_a"), self.user("staff_b"),
                                actor=self.user("mgr_a"))
        self.assertEqual(n, 2, "旧调用方仍拿到整数条数")


# ---------------------------------------------------------------- 5. 批量释放逐条

class TestBatchReleaseDetailed(W6Base):
    """R6-4：统一原因、逐条记录与逐条结果。"""

    def test_01_release_requires_dictionary_reason(self):
        staff_a = self.user("staff_a")
        self.make_customer("R001", NO + "释放客户", owner=staff_a)
        with self.assertRaises(flow.TransferError):
            flow.batch_release(self.user("staff_a"), actor=self.user("gm"), reason="")
        with self.assertRaises(flow.TransferError):
            flow.batch_release(self.user("staff_a"), actor=self.user("gm"), reason="RESIGN")

    def test_02_release_items_and_counts(self):
        staff_a = self.user("staff_a")
        c1 = self.make_customer("R011", NO + "释放甲", owner=staff_a)
        c2 = self.make_customer("R012", NO + "释放乙", owner=staff_a)
        outcome = flow.batch_release_detailed(
            self.user("staff_a"), actor=self.user("gm"), reason="CAPACITY")
        self.assertEqual(outcome.ok_count, 2)
        for c in (c1, c2):
            fresh = self.fresh(c.id)
            self.assertEqual(fresh.pool_status, pool_rules.PUBLIC)
            self.assertEqual(fresh.release_reason, "CAPACITY")
            self.assertIsNone(fresh.dept_id)
            self.assertEqual(self.transfers(c.id), 1)


# ---------------------------------------------------------------- 6. 协办离职

class TestRemoveAllCoownersWiring(W6Base):
    """R6-5 / D76：协办人离职只解除协作并通知主负责人，不写归属流水。"""

    def test_delegates_and_keeps_ownership(self):
        staff_a = self.user("staff_a")
        staff_b = self.user("staff_b")
        c1 = self.make_customer("X001", NO + "协办离职甲", owner=staff_a)
        c2 = self.make_customer("X002", NO + "协办离职乙", owner=self.user("staff_c"))
        # 19a7c1d 收窄后部门经理仅可加本部门员工；c2 属 dept_b，用总经理跨部门添加
        gm = self.user("gm")
        coowners.add_coowner(c1, staff_b, actor=gm)
        coowners.add_coowner(c2, staff_b, actor=gm)

        before = sum(self.transfers(c.id) for c in (c1, c2))
        removed = handover_service.remove_all_coowners_for_user(
            self.user("staff_b"), self.user("mgr_a"), reason="离职处置")
        self.assertEqual(removed, 2)
        self.assertEqual(
            CustomerCoOwner.query.filter_by(user_id=staff_b.id).filter(
                CustomerCoOwner.status == "active").count(), 0)
        for c in (c1, c2):
            self.assertEqual(self.transfers(c.id), before,
                             "R6-5：协办离职不写归属流水")
        self.assertEqual(self.fresh(c1.id).owner_id, staff_a.id, "归属不变")
        # 主负责人收到通知
        rows = NotificationLog.query.filter_by(
            user_id=staff_a.id, event=coowners.EVENT_COOWNER_REMOVED).all()
        self.assertEqual(len(rows), 1)


# ---------------------------------------------------------------- 7. 批次快照 + 归档

class TestHandoverBatch(W6Base):
    """R6-7 / D74：批次内生成快照，部门经理确认归档。"""

    def test_01_snapshot_counts_and_confirm(self):
        staff_a = self.user("staff_a")
        receiver = self.user("staff_b")
        for i in range(3):
            self.make_customer(f"B00{i}", NO + f"批次客户{i}", owner=staff_a)
        leaving = self.user("staff_a")
        batch = handover_service.create_batch(leaving, self.user("mgr_a"),
                                              reason="离职批量移交")
        self.assertEqual(batch.customer_count, 3, "批次内客户数快照")

        outcome = handover_service.apply_batch_transfer(
            batch, leaving, receiver, self.user("mgr_a"))
        self.assertEqual(outcome.ok_count, 3)
        handover_service.finalize_batch(batch, transferred=outcome.ok_count)
        db.session.commit()
        self.assertEqual(batch.transferred_count, 3)
        self.assertEqual(batch.unhandled_count, 0)

        items = HandoverBatchItem.query.filter_by(batch_id=batch.id).all()
        self.assertEqual(len(items), 3)
        self.assertTrue(all(it.result == "ok" for it in items))

        handover_service.confirm_batch(batch, self.user("mgr_a"))
        self.assertEqual(batch.status, "confirmed")
        self.assertEqual(batch.confirmed_by, self.user("mgr_a").id)

    def test_02_failed_item_recorded(self):
        staff_a = self.user("staff_a")
        self.make_customer("F001", NO + "失败客户", owner=staff_a,
                           dept=self._dept(NO + "销售二部", 82))
        batch = handover_service.create_batch(self.user("staff_a"), self.user("gm"))
        outcome = handover_service.apply_batch_transfer(
            batch, self.user("staff_a"), self.user("staff_b"), self.user("gm"))
        handover_service.finalize_batch(batch, transferred=outcome.ok_count)
        db.session.commit()
        items = HandoverBatchItem.query.filter_by(batch_id=batch.id).all()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].result, "failed")
        self.assertIn("数据范围", items[0].reason)
        self.assertEqual(batch.unhandled_count, 1)


# ---------------------------------------------------------------- 8. D46 归属流水

class TestD46HandoverWritesFlow(W6Base):
    """D46：handover_service.apply 改客户归属必须写 customer_transfers。"""

    def test_apply_customers_writes_transfer_flow(self):
        staff_a = self.user("staff_a")
        staff_b = self.user("staff_b")
        c1 = self.make_customer("H001", NO + "交接客户甲", owner=staff_a)
        c2 = self.make_customer("H002", NO + "交接客户乙", owner=staff_a)
        moved = handover_service.apply(self.user("staff_a"), self.user("staff_b"),
                                       ["customers"], self.user("gm"))
        self.assertEqual(moved["customers"], 2)
        for c in (c1, c2):
            fresh = self.fresh(c.id)
            self.assertEqual(fresh.owner_id, staff_b.id)
            flows = CustomerTransfer.query.filter_by(
                customer_id=c.id, action="transfer").all()
            self.assertEqual(len(flows), 1, "D46：改归属必须写一条 transfer 流水")
            self.assertEqual(flows[0].to_user_id, staff_b.id)


# ---------------------------------------------------------------- 9. HTTP 离职处置

class TestOffboardHTTP(W6Base):
    """offboard 路由的权限与端到端：员工禁止 / 经理本部门 / 总经理与超管允许。"""

    def _client(self, key):
        self._clear_login_cache()
        client = self.app.test_client()
        with client.session_transaction() as s:
            s["_user_id"] = str(self.ids[key])
            s["_fresh"] = True
        return client

    def test_01_staff_forbidden(self):
        c = self._client("staff_b")
        self.assertEqual(c.get(f"/admin/offboard?uid={self.ids['staff_a']}").status_code, 403)

    def test_02_manager_cross_dept_forbidden(self):
        c = self._client("mgr_b")
        self.assertEqual(c.get(f"/admin/offboard?uid={self.ids['staff_a']}").status_code, 403)

    def test_03_manager_same_dept_ok_and_page_renders(self):
        c = self._client("mgr_a")
        r = c.get(f"/admin/offboard?uid={self.ids['staff_a']}")
        self.assertEqual(r.status_code, 200)
        body = r.get_data(as_text=True)
        self.assertIn("离职处置", body)

    def test_04_freeze_and_restore_over_http(self):
        c = self._client("gm")
        r = c.post(f"/admin/offboard/{self.ids['staff_a']}/freeze",
                   data={"reason": "离职"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.user("staff_a").status, USER_STATUS_FROZEN)
        r = c.post(f"/admin/offboard/{self.ids['staff_a']}/restore", data={})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.user("staff_a").status, USER_STATUS_ACTIVE)

    def test_05_run_transfer_and_confirm(self):
        staff_a = self.user("staff_a")
        for i in range(2):
            self.make_customer(f"P00{i}", NO + f"HTTP客户{i}", owner=staff_a)
        c = self._client("gm")
        r = c.post(f"/admin/offboard/{self.ids['staff_a']}/run",
                   data={"mode": "transfer", "to_user_id": str(self.ids['staff_b'])})
        self.assertEqual(r.status_code, 302)
        # 两个客户都被移交
        left = handover_service.pending_customer_count(self.user("staff_a"))
        self.assertEqual(left, 0)
        batch = HandoverBatch.query.filter_by(owner_id=self.ids["staff_a"]).first()
        self.assertIsNotNone(batch)
        self.assertEqual(batch.transferred_count, 2)
        c.post(f"/admin/offboard/batch/{batch.id}/confirm", data={})
        self.assertEqual(db.session.get(HandoverBatch, batch.id).status, "confirmed")


if __name__ == "__main__":
    unittest.main(verbosity=2)
