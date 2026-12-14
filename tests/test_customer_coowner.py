"""W4b 协办关系增删 + 认领冷却期（R2-5/D37）+ 通知登记（D38 首写）专项测试。

覆盖派单要求的验证项：
1. 权限矩阵：员工 403；本部门经理成功；跨部门经理 403；总经理成功；超管成功
   （2026-12-08 客户裁定：超管参与业务且不受部门限制）。
2. 上限：5 名有效协办后第 6 名被拒；解除 1 名后可再加；失效/历史协办不计入。
3. 协办人不可自行退出：协办人（含身兼协办人的经理）解除自己 → 403。
4. 不影响归属流水：协办增删前后 ``customer_transfers`` 记录数不变。
5. 协办人可写进展（R5-2）；协办人不可编辑主数据（``can_edit_customer`` 口径）。
6. 协办人不能作为移交确认人（R3-7，HTTP 403）。
7. R2-5 冷却期：驳回后同一人 7 天内再次认领被拒；改成 0 天可再认领；别人不受影响；
   到期（库里时间戳）后可再认领。
8. 通知记录：添加/解除协办各写 ``notification_logs`` 一行（inapp，D38 首写）。
9. 离职解除：``remove_all_for_user`` 全部失效 + 通知主负责人 + 无归属流水。
10. R6-6：服务层候选排序优先协办人 + 移交页标注协办人数。

用独立 PostgreSQL 库 runtime_w4b_coowner（D25：setup_env 硬赋值 DATA_DIR 并清污染变量）。
"""
import os
import sys
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_w4b_coowner")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from domain import customer_pool as pool_rules  # noqa: E402
from extensions import db  # noqa: E402
from models import (Customer, CustomerClaim, CustomerCoOwner, CustomerFollowup,  # noqa: E402
                    CustomerTransfer, Dept, NotificationLog, OpLog, Permission,
                    Role, User, set_setting)
from services import customer_coowner_service as coowners  # noqa: E402
from services import customer_transfer_service as flow  # noqa: E402
from utils.context_factory import build_permission_context  # noqa: E402
from utils.customer_scope import can_edit_customer  # noqa: E402

NO = "CO-"
SETTING_KEY = flow.CLAIM_COOLDOWN_SETTING


# ---------------------------------------------------------------- 库级夹具

class CoownerBase(unittest.TestCase):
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
        # 收尾清掉本夹具数据，测试库跑完保持干净（不残留 CO-* 客户与通知行）
        try:
            cls._clean()
            db.session.commit()
        finally:
            db.session.remove()
            cls._ctx.pop()

    @classmethod
    def _seed(cls):
        set_setting("crm_sales_depts", "")
        set_setting("crm_stale_days", "30")
        set_setting(SETTING_KEY, str(flow.CLAIM_COOLDOWN_DEFAULT_DAYS))
        cls._clean()
        db.session.commit()

        def ensure_role(name):
            row = Role.query.filter_by(name=name).first()
            if not row:
                row = Role(name=name)
                db.session.add(row)
                db.session.commit()
            return row

        def ensure_dept(name, sort):
            row = Dept.query.filter_by(name=name).first()
            if not row:
                row = Dept(name=name, sort=sort)
                db.session.add(row)
                db.session.commit()
            for action in ("view", "edit"):
                if not Permission.query.filter_by(
                        dept_id=row.id, module="customer", action=action).first():
                    db.session.add(Permission(
                        dept_id=row.id, module="customer", action=action, allowed=True))
            db.session.commit()
            return row

        cls.staff_role = ensure_role("W4B员工")
        cls.mgr_role = ensure_role("部门经理")
        cls.gm_role = ensure_role("总经理")
        cls.super_role = ensure_role("超级管理员")
        cls.dept1 = ensure_dept("W4B销售一部", 96)
        cls.dept2 = ensure_dept("W4B销售二部", 97)

        def user(username, name, role_id, dept, **flags):
            row = User.query.filter_by(username=username).first()
            if not row:
                row = User(username=username, real_name=name, dept_id=dept.id,
                           role_id=role_id, password_hash="x", status="启用",
                           must_change_password=False)
                db.session.add(row)
            row.dept_id = dept.id
            row.role_id = role_id
            row.is_dept_manager = flags.get("mgr", False)
            row.is_general_manager = flags.get("gm", False)
            row.status = flags.get("status", "启用")
            db.session.commit()
            return row

        cls.u_staff_a = user("w4b_staff_a", "W4B员工甲", cls.staff_role.id, cls.dept1)
        cls.u_staff_b = user("w4b_staff_b", "W4B员工乙", cls.staff_role.id, cls.dept1)
        cls.u_staff_c = user("w4b_staff_c", "W4B员工丙", cls.staff_role.id, cls.dept1)
        cls.u_staff_d = user("w4b_staff_d", "W4B员工丁", cls.staff_role.id, cls.dept1)
        cls.u_staff_e = user("w4b_staff_e", "W4B员工戊", cls.staff_role.id, cls.dept1)
        cls.u_staff_f = user("w4b_staff_f", "W4B员工己", cls.staff_role.id, cls.dept1)
        cls.u_staff_g = user("w4b_staff_g", "W4B员工庚", cls.staff_role.id, cls.dept2)
        cls.u_staff_x = user("w4b_staff_x", "W4B停用员工", cls.staff_role.id, cls.dept1,
                             status="停用")
        cls.u_mgr1 = user("w4b_mgr1", "W4B一部经理", cls.mgr_role.id, cls.dept1, mgr=True)
        cls.u_mgr2 = user("w4b_mgr2", "W4B二部经理", cls.mgr_role.id, cls.dept2, mgr=True)
        cls.u_gm = user("w4b_gm", "W4B总经理", cls.gm_role.id, cls.dept1, gm=True)
        cls.u_super = user("w4b_super", "W4B超管", cls.super_role.id, cls.dept1)

    @classmethod
    def _clean(cls):
        ids = [c.id for c in Customer.query.filter(
            Customer.customer_no.like(NO + "%")).all()]
        if ids:
            CustomerClaim.query.filter(
                CustomerClaim.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerTransfer.query.filter(
                CustomerTransfer.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerCoOwner.query.filter(
                CustomerCoOwner.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerFollowup.query.filter(
                CustomerFollowup.customer_id.in_(ids)).delete(synchronize_session=False)
            Customer.query.filter(Customer.id.in_(ids)).delete(synchronize_session=False)
        # 通知记录按本夹具用户清理（object_id 是客户编号，删客户后无法反查）
        user_ids = [u.id for u in User.query.filter(
            User.username.like("w4b_%")).all()]
        if user_ids:
            NotificationLog.query.filter(
                NotificationLog.user_id.in_(user_ids)).delete(synchronize_session=False)

    def setUp(self):
        db.session.rollback()
        self._clean()
        db.session.commit()
        set_setting(SETTING_KEY, str(flow.CLAIM_COOLDOWN_DEFAULT_DAYS))
        db.session.commit()

    def users(self):
        keys = ("staff_a", "staff_b", "staff_c", "staff_d", "staff_e", "staff_f",
                "staff_g", "staff_x", "mgr1", "mgr2", "gm", "super")
        attrs = ("u_staff_a", "u_staff_b", "u_staff_c", "u_staff_d", "u_staff_e",
                 "u_staff_f", "u_staff_g", "u_staff_x", "u_mgr1", "u_mgr2",
                 "u_gm", "u_super")
        return {key: db.session.get(User, getattr(self, attr).id)
                for key, attr in zip(keys, attrs)}

    def customer(self, no, name, owner=None, status=None, reason=None, dept=None):
        """按 no 幂等建档；owner 传 User 或 None；status 默认由 owner 推断。"""
        row = Customer.query.filter_by(customer_no=NO + no).first()
        if not row:
            row = Customer(customer_no=NO + no, name=name)
            db.session.add(row)
            db.session.flush()
        row.pool_status = status or (
            pool_rules.PUBLIC if owner is None else pool_rules.PRIVATE)
        row.owner_id = owner.id if owner else None
        row.owner_name = owner.real_name if owner else None
        # D80：非私有客户不得有归属部门
        if row.pool_status != pool_rules.PRIVATE:
            row.dept_id = None
        else:
            row.dept_id = (dept.id if dept else (owner.dept_id if owner else self.dept1.id))
        row.release_reason = reason
        db.session.commit()
        return db.session.get(Customer, row.id)

    # ------------------------------------------------------------ 工具

    def active(self, customer_id):
        return CustomerCoOwner.query.filter_by(
            customer_id=customer_id, status="active").count()

    def transfers(self, customer_id):
        return CustomerTransfer.query.filter_by(customer_id=customer_id).count()

    def notify_rows(self, user_id, event=None):
        query = NotificationLog.query.filter_by(user_id=user_id)
        if event:
            query = query.filter_by(event=event)
        return query.all()

    def _login(self, attrib):
        """登录态注入（本类长驻 app context，先清 Flask-Login 在 g 上的缓存）。"""
        from flask import g

        g.pop("_login_user", None)
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(getattr(self, attrib).id)
            sess["_fresh"] = True
        return client

    def fresh(self, cid):
        db.session.expire_all()
        return db.session.get(Customer, cid)


# ---------------------------------------------------------------- 1. 权限矩阵

class TestPermissionMatrix(CoownerBase):
    """表 3-2 + 权限表：员工禁止 / 部门经理本部门 / 总经理全部。"""

    def test_staff_add_is_denied_at_service_level(self):
        u = self.users()
        c = self.customer("P001", "员工禁加客户", owner=u["staff_a"])
        with self.assertRaises(coowners.CoownerPermissionError):
            coowners.add_coowner(c, u["staff_b"], actor=u["staff_a"])
        self.assertEqual(self.active(c.id), 0, "员工添加协办必须被服务层拒绝")

    def test_staff_add_is_403_over_http(self):
        u = self.users()
        c = self.customer("P002", "员工禁加HTTP", owner=u["staff_a"])
        client = self._login("u_staff_a")
        resp = client.post(f"/crm/customers/{c.id}/coowners/add",
                           data={"user_id": str(u["staff_b"].id)})
        # 夹具已给该部门 customer.view/edit 权限，403 只可能来自服务层判定
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.active(c.id), 0)

    def test_staff_remove_is_denied(self):
        u = self.users()
        c = self.customer("P003", "员工禁解客户", owner=u["staff_a"])
        coowners.add_coowner(c, u["staff_b"], actor=u["mgr1"])
        with self.assertRaises(coowners.CoownerPermissionError):
            coowners.remove_coowner(c, u["staff_b"], actor=u["staff_a"])
        self.assertEqual(self.active(c.id), 1, "员工解除协办必须被服务层拒绝")

    def test_dept_manager_adds_own_department_customer(self):
        u = self.users()
        c = self.customer("P004", "本部门经理可加", owner=u["staff_a"])
        row = coowners.add_coowner(c, u["staff_b"], actor=u["mgr1"])
        self.assertEqual(row.status, "active")
        self.assertEqual(row.added_by, u["mgr1"].id)
        self.assertEqual(self.active(c.id), 1)

    def test_manager_cannot_add_other_department_employee(self):
        """部门经理只能添加本部门员工：跨部门目标员工服务层与 HTTP 均拒绝。"""
        u = self.users()
        c = self.customer("P004B", "本部门经理跨部门加人", owner=u["staff_a"])
        with self.assertRaises(coowners.CoownerPermissionError):
            coowners.add_coowner(c, u["staff_g"], actor=u["mgr1"])
        self.assertEqual(self.active(c.id), 0)
        client = self._login("u_mgr1")
        resp = client.post(f"/crm/customers/{c.id}/coowners/add",
                           data={"user_id": str(u["staff_g"].id)})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.active(c.id), 0)

    def test_gm_can_add_other_department_employee(self):
        u = self.users()
        c = self.customer("P004C", "总经理跨部门加人", owner=u["staff_a"])
        row = coowners.add_coowner(c, u["staff_g"], actor=u["gm"])
        self.assertEqual(row.status, "active")
        self.assertEqual(self.active(c.id), 1)

    def test_candidate_users_follow_data_scope(self):
        """协办候选与可见范围一致：经理仅本部门、总经理/超管全部、员工为空。"""
        u = self.users()
        c = self.customer("P004D", "候选范围客户", owner=u["staff_a"])
        mgr_ids = {row.id for row in coowners.assignable_coowner_users(c, u["mgr1"])}
        self.assertIn(u["staff_b"].id, mgr_ids)
        self.assertIn(u["mgr1"].id, mgr_ids)
        self.assertNotIn(u["staff_g"].id, mgr_ids, "部门经理候选不得含其他部门员工")
        self.assertNotIn(u["mgr2"].id, mgr_ids)
        gm_ids = {row.id for row in coowners.assignable_coowner_users(c, u["gm"])}
        self.assertIn(u["staff_g"].id, gm_ids)
        self.assertIn(u["staff_a"].id, gm_ids)
        self.assertEqual(coowners.assignable_coowner_users(c, u["staff_b"]), [])
        # 详情页下拉只渲染本部门候选，不渲染其他部门员工
        body = self._login("u_mgr1").get(f"/customers/{c.id}").get_data(as_text=True)
        self.assertIn("W4B员工乙", body)
        self.assertNotIn(f'value="{u["staff_g"].id}"', body,
                         "部门经理页面不应出现其他部门员工候选")

    def test_cross_department_manager_is_denied(self):
        u = self.users()
        c = self.customer("P005", "跨部门经理禁加", owner=u["staff_a"])
        with self.assertRaises(coowners.CoownerPermissionError):
            coowners.add_coowner(c, u["staff_b"], actor=u["mgr2"])
        client = self._login("u_mgr2")
        resp = client.post(f"/crm/customers/{c.id}/coowners/add",
                           data={"user_id": str(u["staff_b"].id)})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.active(c.id), 0)

    def test_gm_adds_and_removes_any_department_customer(self):
        u = self.users()
        c1 = self.customer("P006", "总经理跨部门一", owner=u["staff_g"], dept=self.dept2)
        c2 = self.customer("P007", "总经理本部门二", owner=u["staff_a"])
        coowners.add_coowner(c1, u["staff_a"], actor=u["gm"])
        coowners.add_coowner(c2, u["staff_c"], actor=u["gm"])
        self.assertEqual(self.active(c1.id), 1)
        self.assertEqual(self.active(c2.id), 1)
        coowners.remove_coowner(c1, u["staff_a"], actor=u["gm"])
        self.assertEqual(self.active(c1.id), 0)

    def test_super_admin_is_allowed(self):
        """有意翻转：原断言编码的是 2026-12-08 之前的旧口径「超管不参与业务操作」。

        2026-12-08 客户裁定：超管参与业务、拥有最高权限、不受部门限制，
        因此超管加协办人必须在服务层与 HTTP 两层都成功。
        """
        u = self.users()
        c = self.customer("P008", "超管可加", owner=u["staff_a"])
        row = coowners.add_coowner(c, u["staff_b"], actor=u["super"])
        self.assertEqual(row.status, "active")
        self.assertEqual(self.active(c.id), 1)
        # HTTP：超管过 module_permission 直通 + 服务层放行 → 302 跳回详情
        c2 = self.customer("P008B", "超管可加HTTP", owner=u["staff_a"])
        client = self._login("u_super")
        resp = client.post(f"/crm/customers/{c2.id}/coowners/add",
                           data={"user_id": str(u["staff_c"].id)})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.active(c2.id), 1)


# ---------------------------------------------------------------- 2. 上限

class TestActiveCap(CoownerBase):
    """R1-9：0～5 名有效协办；上限只数 status='active'。"""

    def _fill(self, customer, users):
        for user in users:
            coowners.add_coowner(customer, user, actor=self.users()["mgr1"])

    def test_sixth_coowner_is_rejected_with_message(self):
        u = self.users()
        c = self.customer("L001", "上限五名客户", owner=u["staff_a"])
        self._fill(c, [u["staff_b"], u["staff_c"], u["staff_d"], u["staff_e"],
                       u["staff_f"]])
        self.assertEqual(self.active(c.id), 5)
        with self.assertRaises(coowners.CoownerError) as ctx:
            coowners.add_coowner(c, u["staff_g"], actor=u["gm"])
        self.assertIn("上限", str(ctx.exception))
        self.assertIn("5", str(ctx.exception))
        self.assertEqual(self.active(c.id), 5, "第 6 人不得落库")

    def test_can_add_after_removing_one(self):
        u = self.users()
        c = self.customer("L002", "解除后可再加", owner=u["staff_a"])
        self._fill(c, [u["staff_b"], u["staff_c"], u["staff_d"], u["staff_e"],
                       u["staff_f"]])
        coowners.remove_coowner(c, u["staff_b"], actor=u["mgr1"])
        self.assertEqual(self.active(c.id), 4)
        coowners.add_coowner(c, u["staff_g"], actor=u["gm"])
        self.assertEqual(self.active(c.id), 5, "解除 1 名后应能再加到 5 名")

    def test_removed_history_rows_do_not_count(self):
        """失效/历史协办不计入上限：4 有效 + 2 失效 → 仍可加第 5 名。"""
        u = self.users()
        c = self.customer("L003", "失效不计入", owner=u["staff_a"])
        self._fill(c, [u["staff_b"], u["staff_c"], u["staff_d"], u["staff_e"]])
        # 造两条历史（removed）协办：一条由 add 后再 remove，一条直接插历史行
        coowners.add_coowner(c, u["staff_f"], actor=u["mgr1"])
        coowners.remove_coowner(c, u["staff_f"], actor=u["mgr1"])
        db.session.add(CustomerCoOwner(
            customer_id=c.id, user_id=u["staff_g"].id, status="removed",
            added_by=u["mgr1"].id, removed_by=u["mgr1"].id,
            removed_at=datetime.now() - timedelta(days=30)))
        db.session.commit()
        self.assertEqual(self.active(c.id), 4)
        self.assertEqual(CustomerCoOwner.query.filter_by(customer_id=c.id).count(), 6)
        coowners.add_coowner(c, u["staff_f"], actor=u["mgr1"])
        self.assertEqual(self.active(c.id), 5, "失效协办不得占用上限名额")
        with self.assertRaises(coowners.CoownerError) as ctx:
            coowners.add_coowner(c, u["staff_g"], actor=u["gm"])
        self.assertIn("上限", str(ctx.exception), "计数口径正确后第 6 名仍被拒")

    def test_owner_and_duplicate_and_public_and_disabled_are_rejected(self):
        u = self.users()
        c = self.customer("L004", "拒绝口径客户", owner=u["staff_a"])
        with self.assertRaises(coowners.CoownerError):
            coowners.add_coowner(c, u["staff_a"], actor=u["mgr1"])  # 主负责人本人
        coowners.add_coowner(c, u["staff_b"], actor=u["mgr1"])
        with self.assertRaises(coowners.CoownerError):
            coowners.add_coowner(c, u["staff_b"], actor=u["mgr1"])  # 重复有效
        with self.assertRaises(coowners.CoownerError):
            coowners.add_coowner(c, u["staff_x"], actor=u["mgr1"])  # 停用账号
        public = self.customer("L005", "公共池客户", owner=None,
                               status=pool_rules.PUBLIC)
        with self.assertRaises(coowners.CoownerError):
            coowners.add_coowner(public, u["staff_b"], actor=u["mgr1"])


# ---------------------------------------------------------------- 3. 协办人不可自行退出

class TestSelfExit(CoownerBase):
    def test_coowner_cannot_remove_himself(self):
        u = self.users()
        c = self.customer("S001", "协办自行退出客户", owner=u["staff_a"])
        coowners.add_coowner(c, u["staff_b"], actor=u["mgr1"])
        with self.assertRaises(coowners.CoownerPermissionError):
            coowners.remove_coowner(c, u["staff_b"], actor=u["staff_b"])
        self.assertEqual(self.active(c.id), 1, "协办人自己解除不得生效")
        client = self._login("u_staff_b")
        row = CustomerCoOwner.query.filter_by(
            customer_id=c.id, user_id=u["staff_b"].id, status="active").one()
        resp = client.post(f"/crm/customers/{c.id}/coowners/{row.id}/remove")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.active(c.id), 1)

    def test_manager_who_is_coowner_cannot_remove_himself(self):
        """「协办人不可自行退出」按身份判定：身兼协办人的经理解除自己也拒绝。"""
        u = self.users()
        c = self.customer("S002", "经理兼协办客户", owner=u["staff_a"])
        coowners.add_coowner(c, u["mgr1"], actor=u["gm"])
        with self.assertRaises(coowners.CoownerPermissionError):
            coowners.remove_coowner(c, u["mgr1"], actor=u["mgr1"])
        self.assertEqual(self.active(c.id), 1)
        # 同一经理解除**别人**仍是允许的（管理角色有效）
        coowners.add_coowner(c, u["staff_b"], actor=u["mgr1"])
        coowners.remove_coowner(c, u["staff_b"], actor=u["mgr1"])
        self.assertEqual(self.active(c.id), 1)


# ---------------------------------------------------------------- 4. 不影响归属流水

class TestNoOwnershipFlow(CoownerBase):
    def test_add_and_remove_never_write_transfer_flow(self):
        u = self.users()
        c = self.customer("F001", "协办不动流水", owner=u["staff_a"])
        before = self.transfers(c.id)
        coowners.add_coowner(c, u["staff_b"], actor=u["mgr1"])
        coowners.add_coowner(c, u["staff_c"], actor=u["mgr1"])
        coowners.remove_coowner(c, u["staff_b"], actor=u["mgr1"])
        self.assertEqual(self.transfers(c.id), before, "R3-7：协办增删不写归属流水")
        self.assertEqual(before, 0)
        self.assertEqual(
            db.session.get(Customer, c.id).owner_id, u["staff_a"].id,
            "协办增删不改归属")


# ---------------------------------------------------------------- 5. 进展 / 主数据

class TestProgressAndMasterdata(CoownerBase):
    def test_coowner_can_write_followup_and_is_recorded(self):
        u = self.users()
        c = self.customer("W001", "协办写进展客户", owner=u["staff_a"])
        coowners.add_coowner(c, u["staff_b"], actor=u["mgr1"])
        client = self._login("u_staff_b")
        # R5-1（W5a 校订）：三项必填（方式/内容 ≥10 字/下次跟进时间）由服务端强制；
        # 原夹具缺 next_at 且内容只有 8 字，编码的是 D49 旧宽松行为。补齐后断言
        # 语义不变（协办人可写进展、记录填写人），并顺带核对新的 user_id 列。
        resp = client.post(f"/customers/{c.id}/followups",
                           data={"follow_date": date.today().isoformat(),
                                 "way": "电话",
                                 "content": "协办人填写的进展记录",
                                 "next_at": (date.today() + timedelta(days=7)).isoformat(),
                                 "owner_id": str(u["staff_b"].id)})
        self.assertEqual(resp.status_code, 302, "R5-2：协办人可填写进展")
        row = CustomerFollowup.query.filter_by(customer_id=c.id, status="active").one()
        self.assertEqual(row.owner_id, u["staff_b"].id, "进展必须记录填写人")
        self.assertEqual(row.owner_name, u["staff_b"].real_name)
        self.assertEqual(row.user_id, u["staff_b"].id,
                         "R5-2：user_id 必须是实际提交人")
        self.assertEqual(row.content, "协办人填写的进展记录")

    def test_coowner_cannot_edit_masterdata_scope(self):
        """§3.1.2：协办人不可编辑客户主数据（与 can_edit_customer 现状同口径）。"""
        u = self.users()
        c = self.customer("W002", "协办改主数据客户", owner=u["staff_a"])
        coowners.add_coowner(c, u["staff_b"], actor=u["mgr1"])
        self.assertTrue(can_edit_customer(c, build_permission_context(u["staff_a"])))
        self.assertFalse(can_edit_customer(c, build_permission_context(u["staff_b"])),
                         "协办人不得具备主数据编辑权限")

    def test_coowner_edits_whitelist_but_not_key_fields_over_http(self):
        """【A3 翻转】协办人按字段级白名单编辑（表 3-2「编辑业务字段」）。

        **原断言编码的是 D41/D43 的「严格解」**：协办人对客户主数据一律 403。
        2026-12-09 客户裁定按 V1.3 表 3-2 给协办人「编辑**业务字段**」的权利，
        字段清单收口为 ``services/customer_coowner_edit.py::COOWNER_EDITABLE_FIELDS``
        （行业/地区/地区编码/客户类型/地址/备注）。故：
          * 打开编辑页 → 200（放行）；
          * 改**白名单字段**（地址）→ 302 且落库；
          * 改**非白名单**（名称等关键字段）→ 403 且不落库、不进入 A4 二次确认。
        """
        u = self.users()
        c = self.customer("W003", "协办改主数据HTTP", owner=u["staff_a"])
        coowners.add_coowner(c, u["staff_b"], actor=u["mgr1"])
        cid, name_before = c.id, c.name
        client = self._login("u_staff_b")
        form = {
            "customer_no": c.customer_no, "name": name_before,
            "credit_code": c.credit_code or "", "tax_no": c.tax_no or "",
            "type": c.type or "", "stage": c.stage or "线索",
            "industry": c.industry or "", "region": c.region or "",
            "region_code": c.region_code or "", "level": c.level or "",
            "status": c.status or "合作中", "dept_id": str(self.dept1.id),
            "address": c.address or "", "remark": c.remark or "",
        }
        # A3：有效协办人可进入编辑页（不再 403）
        self.assertEqual(client.get(f"/customers/{cid}/edit").status_code, 200,
                         "A3：有效协办人可打开编辑页")
        # 白名单字段（地址）→ 302 且落库
        resp = client.post(f"/customers/{cid}/edit",
                           data=dict(form, address="协办人改的地址"))
        self.assertEqual(resp.status_code, 302, "A3：协办人可改白名单字段")
        self.assertEqual(self.fresh(cid).address, "协办人改的地址")
        # 非白名单关键字段（名称）变更：403，且不落库、不进入 A4 二次确认流程
        resp = client.post(f"/customers/{cid}/edit",
                           data=dict(form, name="被协办改掉的名称"))
        self.assertEqual(resp.status_code, 403, "协办人改关键字段必须 403")
        self.assertEqual(self.fresh(cid).name, name_before,
                         "越权的关键字段变更不得落库")


# ---------------------------------------------------------------- 6. 移交确认人

class TestTransferConfirmer(CoownerBase):
    def test_coowner_cannot_be_transfer_actor(self):
        """R3-7：协办人不能发起/确认移交（本流程确认人=发起人），HTTP 403。"""
        u = self.users()
        c = self.customer("T001", "协办确认人客户", owner=u["staff_b"])
        coowners.add_coowner(c, u["mgr1"], actor=u["gm"])
        client = self._login("u_mgr1")
        before = self.transfers(c.id)
        resp = client.post(f"/crm/customers/{c.id}/transfer", data={
            "to_user_id": str(u["staff_a"].id), "confirm": "1",
            "reason": "DEPT_ADJUST", "note": "部门调整"})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.fresh(c.id).owner_id, u["staff_b"].id)
        self.assertEqual(self.transfers(c.id), before, "被拒的移交不得写流水")

    def test_non_coowner_manager_can_transfer(self):
        """对照组：同一位经理在不是协办人时可以通过（拦截是协办身份导致）。"""
        u = self.users()
        c = self.customer("T002", "非协办经理移交", owner=u["staff_b"])
        client = self._login("u_mgr1")
        resp = client.post(f"/crm/customers/{c.id}/transfer", data={
            "to_user_id": str(u["staff_a"].id), "confirm": "1",
            "reason": "DEPT_ADJUST", "note": "部门调整"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.fresh(c.id).owner_id, u["staff_a"].id)

    def test_transfer_page_marks_coowners_and_count(self):
        """R6-6：移交页标注协办人数，候选里协办人带「协办」标记且排在最前。"""
        u = self.users()
        c = self.customer("T003", "移交页标注客户", owner=u["staff_a"])
        coowners.add_coowner(c, u["staff_e"], actor=u["mgr1"])
        candidates = [u["staff_b"], u["staff_c"], u["staff_d"], u["staff_e"]]
        ordered = coowners.order_handover_candidates(c, candidates)
        self.assertEqual(ordered[0].id, u["staff_e"].id, "协办人必须优先展示")
        self.assertEqual([x.id for x in ordered[1:]],
                         [u["staff_b"].id, u["staff_c"].id, u["staff_d"].id],
                         "非协办候选保持原顺序")
        body = self._login("u_mgr1").get(
            f"/crm/customers/{c.id}/transfer").get_data(as_text=True)
        self.assertIn("协办人", body)
        self.assertIn("· 协办", body)
        self.assertIn("1 人", body)


# ---------------------------------------------------------------- 7. R2-5 冷却期

class TestClaimCooldown(CoownerBase):
    """D37：驳回后同一申请人同一客户 7 天内不可重复认领（可配置）。"""

    def _rejected_claim(self, customer, claimant, approver):
        row = flow.claim(customer, claimant, actor=claimant, reason="测试认领理由", followup_plan="测试跟进计划")
        flow.approve_claim(row, False, actor=approver, opinion="不合适")
        return row

    def test_rejected_claimant_is_blocked_within_cooldown(self):
        u = self.users()
        c = self.customer("D001", "冷却期客户", owner=None, status=pool_rules.PUBLIC)
        self._rejected_claim(c, u["staff_b"], u["mgr1"])
        fresh = self.fresh(c.id)
        self.assertEqual(fresh.pool_status, pool_rules.PUBLIC, "驳回后回公共池")
        self.assertEqual(fresh.claim_status, "", "驳回后 claim_status 清空")
        self.assertIsNone(fresh.owner_id)
        with self.assertRaises(flow.TransferError) as ctx:
            flow.claim(self.fresh(c.id), u["staff_b"], actor=u["staff_b"], reason="测试认领理由", followup_plan="测试跟进计划")
        message = str(ctx.exception)
        self.assertIn("不可重复认领", message)
        self.assertIn("7", message)
        self.assertEqual(
            CustomerClaim.query.filter_by(customer_id=c.id, status="pending").count(), 0,
            "被拒的认领不得落库")
        self.assertEqual(fresh.claim_status, "", "被拒的认领不得改客户状态")

    def test_cooldown_is_configurable_and_zero_allows_reclaim(self):
        u = self.users()
        c = self.customer("D002", "冷却可配置客户", owner=None,
                          status=pool_rules.PUBLIC)
        self._rejected_claim(c, u["staff_b"], u["mgr1"])
        set_setting(SETTING_KEY, "0")   # 配置改成 0 天 → 立即可再认领
        db.session.commit()
        self.assertEqual(flow.claim_cooldown_days(), 0)
        row = flow.claim(self.fresh(c.id), u["staff_b"], actor=u["staff_b"], reason="测试认领理由", followup_plan="测试跟进计划")
        self.assertEqual(row.status, "pending")

    def test_other_person_is_not_affected_by_claimant_cooldown(self):
        u = self.users()
        c = self.customer("D003", "冷却只限本人客户", owner=None,
                          status=pool_rules.PUBLIC)
        self._rejected_claim(c, u["staff_b"], u["mgr1"])
        # 同一客户，别人不受乙的冷却期影响
        row = flow.claim(self.fresh(c.id), u["staff_a"], actor=u["staff_a"], reason="测试认领理由", followup_plan="测试跟进计划")
        self.assertEqual(row.status, "pending")
        self.assertEqual(row.claimant_id, u["staff_a"].id)

    def test_cooldown_expires_by_database_timestamp(self):
        """判定依据是库里的裁决时间戳：把它改到 8 天前，冷却即失效。"""
        u = self.users()
        c = self.customer("D004", "冷却到期客户", owner=None, status=pool_rules.PUBLIC)
        row = self._rejected_claim(c, u["staff_b"], u["mgr1"])
        decision = db.session.get(CustomerClaim, row.id).approved_at
        self.assertIsNotNone(decision, "驳回必须写裁决时间（R2-5 判定依据）")
        CustomerClaim.query.filter_by(id=row.id).update(
            {"approved_at": datetime.now() - timedelta(days=8)},
            synchronize_session=False)
        db.session.commit()
        db.session.expire_all()
        last = flow._last_rejected_decision_at(c.id, u["staff_b"].id)
        self.assertIsNotNone(last, "判定依据来自库内行，不依赖内存")
        self.assertLess(last, datetime.now() - timedelta(days=7),
                        "库里裁决时间已超出 7 天冷却窗")
        fresh = flow.claim(self.fresh(c.id), u["staff_b"], actor=u["staff_b"], reason="测试认领理由", followup_plan="测试跟进计划")
        self.assertEqual(fresh.status, "pending", "冷却期已过应可再认领")

    def test_reject_records_decision_time_and_cooldown_basis(self):
        u = self.users()
        c = self.customer("D005", "驳回记录依据", owner=None, status=pool_rules.PUBLIC)
        row = self._rejected_claim(c, u["staff_b"], u["mgr1"])
        claim = db.session.get(CustomerClaim, row.id)
        self.assertEqual(claim.status, "rejected")
        self.assertIsNotNone(claim.approved_at)
        self.assertEqual(claim.opinion, "不合适")
        reject_log = CustomerTransfer.query.filter_by(
            customer_id=c.id, action=flow.ACTION_CLAIM_REJECT).one()
        self.assertIn(SETTING_KEY, reject_log.note or "",
                      "驳回流水必须记录冷却依据（配置键）")
        self.assertIsNone(flow._last_rejected_decision_at(c.id, u["staff_a"].id),
                          "从未被驳回的申请人无冷却记录")

    def test_claim_cooldown_setting_falls_back_on_garbage(self):
        set_setting(SETTING_KEY, "abc")
        db.session.commit()
        self.assertEqual(flow.claim_cooldown_days(),
                         flow.CLAIM_COOLDOWN_DEFAULT_DAYS)
        set_setting(SETTING_KEY, "-3")
        db.session.commit()
        self.assertEqual(flow.claim_cooldown_days(),
                         flow.CLAIM_COOLDOWN_DEFAULT_DAYS)


# ---------------------------------------------------------------- 8. 通知登记（D38）

class TestNotificationWrite(CoownerBase):
    def test_add_coowner_writes_inapp_notification(self):
        u = self.users()
        c = self.customer("N001", "通知登记客户", owner=u["staff_a"])
        before = len(self.notify_rows(u["staff_b"].id))
        coowners.add_coowner(c, u["staff_b"], actor=u["mgr1"])
        rows = self.notify_rows(u["staff_b"].id, coowners.EVENT_COOWNER_ADDED)
        self.assertEqual(len(rows) - before, 1, "添加协办应新增 1 行通知记录")
        row = rows[-1]
        self.assertEqual(row.channel, coowners.CHANNEL_INAPP)
        self.assertEqual(row.object_type, "customer")
        self.assertEqual(row.object_id, c.customer_no)
        self.assertEqual(row.status, "pending")
        self.assertEqual(row.user_id, u["staff_b"].id)

    def test_remove_coowner_writes_notification_to_removed_user(self):
        u = self.users()
        c = self.customer("N002", "解除通知客户", owner=u["staff_a"])
        coowners.add_coowner(c, u["staff_b"], actor=u["mgr1"])
        coowners.remove_coowner(c, u["staff_b"], actor=u["mgr1"])
        rows = self.notify_rows(u["staff_b"].id, coowners.EVENT_COOWNER_REMOVED)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].object_id, c.customer_no)


# ---------------------------------------------------------------- 9. 离职联动

class TestRemoveAllForUser(CoownerBase):
    def test_remove_all_deactivates_notifies_owner_and_keeps_flow_clean(self):
        u = self.users()
        c1 = self.customer("R001", "离职解除一", owner=u["staff_a"])
        c2 = self.customer("R002", "离职解除二", owner=u["staff_a"])
        c3 = self.customer("R003", "离职解除三", owner=u["staff_c"])
        for c in (c1, c2, c3):
            coowners.add_coowner(c, u["staff_b"], actor=u["mgr1"])
        # 混入一条别人的协办，确认离职解除只动离职者的 active
        coowners.add_coowner(c1, u["staff_d"], actor=u["mgr1"])
        transfers_before = sum(self.transfers(c.id) for c in (c1, c2, c3))
        count = coowners.remove_all_for_user(u["staff_b"], actor=u["mgr1"], reason="离职交接")
        self.assertEqual(count, 3)
        self.assertEqual(
            CustomerCoOwner.query.filter_by(user_id=u["staff_b"].id).filter(
                CustomerCoOwner.status == "active").count(), 0,
            "离职后该用户不得残留有效协办")
        self.assertEqual(self.active(c1.id), 1, "他人协办不受影响")
        owners = {c1.id: u["staff_a"].id, c2.id: u["staff_a"].id, c3.id: u["staff_c"].id}
        for c in (c1, c2, c3):
            self.assertEqual(self.transfers(c.id), 0, "R6-5：离职解除不写归属流水")
            self.assertEqual(db.session.get(Customer, c.id).owner_id, owners[c.id],
                             "R6-5：客户归属不变")
        # 主负责人收到通知（c1、c2 主负责人是甲，c3 是丙）
        self.assertEqual(len(self.notify_rows(u["staff_a"].id,
                                             coowners.EVENT_COOWNER_REMOVED)), 2)
        self.assertEqual(len(self.notify_rows(u["staff_c"].id,
                                             coowners.EVENT_COOWNER_REMOVED)), 1)
        self.assertEqual(transfers_before, 0)
        logs = OpLog.query.filter(OpLog.action == "解除协办人（离职联动）").all()
        self.assertGreaterEqual(len(logs), 3, "每次变更都要写操作日志")


# ---------------------------------------------------------------- 10. 操作日志

class TestAuditLog(CoownerBase):
    def test_add_and_remove_write_op_log_with_operator_target_and_customer_no(self):
        u = self.users()
        c = self.customer("A001", "操作日志客户", owner=u["staff_a"])
        before = OpLog.query.count()
        coowners.add_coowner(c, u["staff_b"], actor=u["mgr1"])
        coowners.remove_coowner(c, u["staff_b"], actor=u["mgr1"])
        logs = OpLog.query.order_by(OpLog.id.desc()).limit(2).all()
        self.assertEqual(OpLog.query.count() - before, 2)
        add_log, remove_log = logs[1], logs[0]
        for log, action in ((add_log, "添加协办人"), (remove_log, "解除协办人")):
            self.assertEqual(log.action, action)
            self.assertEqual(log.object_type, "客户")
            self.assertEqual(log.object_id, c.customer_no, "日志必须含客户编号")
            self.assertEqual(log.operator, u["mgr1"].real_name, "日志必须含操作人")
            self.assertIn(u["staff_b"].real_name, log.detail, "日志必须含被增删人")


# ---------------------------------------------------------------- 11. 详情页界面

class TestCoownerDetailPage(CoownerBase):
    def test_manager_sees_list_and_add_entry(self):
        u = self.users()
        c = self.customer("V001", "详情页管理客户", owner=u["staff_a"])
        coowners.add_coowner(c, u["staff_b"], actor=u["mgr1"])
        body = self._login("u_mgr1").get(f"/customers/{c.id}").get_data(as_text=True)
        self.assertIn("协办人", body)
        self.assertIn("W4B员工乙", body)
        self.assertIn("添加协办", body)
        self.assertIn(f"/crm/customers/{c.id}/coowners/add", body)
        self.assertIn("/coowners/", body)

    def test_coowner_sees_list_but_no_add_entry(self):
        u = self.users()
        c = self.customer("V002", "详情页协办视角", owner=u["staff_a"])
        coowners.add_coowner(c, u["staff_b"], actor=u["mgr1"])
        body = self._login("u_staff_b").get(f"/customers/{c.id}").get_data(as_text=True)
        self.assertIn("协办人", body)
        self.assertIn("W4B员工乙", body)
        self.assertNotIn("添加协办", body, "员工不得出现添加协办入口")
        self.assertNotIn(f"/crm/customers/{c.id}/coowners/add", body)
        self.assertNotIn(f"/crm/customers/{c.id}/coowners/", body,
                         "员工页面不得出现解除入口")

    def test_at_limit_hides_add_form(self):
        u = self.users()
        c = self.customer("V003", "满员详情页", owner=u["staff_a"])
        for key in ("staff_b", "staff_c", "staff_d", "staff_e", "staff_f"):
            coowners.add_coowner(c, u[key], actor=u["mgr1"])
        body = self._login("u_mgr1").get(f"/customers/{c.id}").get_data(as_text=True)
        self.assertIn("已达上限", body)
        self.assertNotIn(f"/crm/customers/{c.id}/coowners/add", body)

    def test_remove_route_rejects_foreign_coowner_id(self):
        u = self.users()
        c1 = self.customer("V004", "路由归属一", owner=u["staff_a"])
        c2 = self.customer("V005", "路由归属二", owner=u["staff_a"])
        coowners.add_coowner(c1, u["staff_b"], actor=u["mgr1"])
        row = CustomerCoOwner.query.filter_by(
            customer_id=c1.id, user_id=u["staff_b"].id, status="active").one()
        resp = self._login("u_mgr1").post(
            f"/crm/customers/{c2.id}/coowners/{row.id}/remove")
        self.assertEqual(resp.status_code, 404, "协办行与客户不匹配必须 404")
        self.assertEqual(self.active(c1.id), 1)


# ---------------------------------------------------------------- 12. 服务层纯函数

class TestServiceHelpers(CoownerBase):
    def test_can_manage_coowners_matrix(self):
        """【有意翻转】``u_super`` 一行原断言 ``assertFalse``，编码的是 2026-12-08
        之前的旧口径「超管不参与业务」。按该日客户裁定改为 ``assertTrue``。
        """
        u = self.users()
        c = self.customer("H001", "权限函数客户", owner=u["staff_a"])
        self.assertTrue(coowners.can_manage_coowners(c, u["mgr1"]))
        self.assertTrue(coowners.can_manage_coowners(c, u["gm"]))
        self.assertFalse(coowners.can_manage_coowners(c, u["staff_a"]))
        self.assertFalse(coowners.can_manage_coowners(c, u["staff_b"]))
        self.assertFalse(coowners.can_manage_coowners(c, u["mgr2"]), "跨部门经理无权")
        self.assertTrue(coowners.can_manage_coowners(c, u["super"]),
                        "超管参与业务且不受部门限制（2026-12-08 裁定）")
        c2 = self.customer("H002", "二部客户", owner=u["staff_g"], dept=self.dept2)
        self.assertTrue(coowners.can_manage_coowners(c2, u["mgr2"]))
        self.assertFalse(coowners.can_manage_coowners(c2, u["mgr1"]))

    def test_list_coowners_only_returns_active(self):
        u = self.users()
        c = self.customer("H003", "列表口径客户", owner=u["staff_a"])
        coowners.add_coowner(c, u["staff_b"], actor=u["mgr1"])
        coowners.add_coowner(c, u["staff_c"], actor=u["mgr1"])
        coowners.remove_coowner(c, u["staff_b"], actor=u["mgr1"])
        rows = coowners.list_coowners(c)
        self.assertEqual([row.user_id for row in rows], [u["staff_c"].id])
        self.assertEqual(coowners.coowner_count(c), 1)

    def test_max_active_coowners_is_five(self):
        self.assertEqual(coowners.MAX_ACTIVE_COOWNERS, 5,
                         "R1-9：协办人 0～5 人")


if __name__ == "__main__":
    unittest.main(verbosity=2)
