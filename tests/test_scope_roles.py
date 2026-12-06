"""数据范围的角色口径：超管与总经理**不受部门限制**（V1.3 §3.1.3 / 表 3-2，D94）。

口径（客户 2026-12-06 明确）
-------------------------
* 超级管理员：全部数据（但不参与业务写操作）；
* 总经理：全部销售部门的数据，**不受本部门限制**；
* 部门经理：本部门；
* 员工：本人主负责 + 本人协办（协办可跨部门）。

本文件守的是 `utils/scope.py` 的 `apply_scope` / `in_scope` / `get_scoped_or_404`
—— 这条链路服务「通用资产」入口（全局搜索、首页统计、附件下载、离职交接）。
历史上它只对超管放行，总经理被当成"本部门员工"，在其它部门的数据上全部看不到。
`customer_query` / `customer_visible` 那条链路另由 test_customer_scope 覆盖。

用独立库 runtime_scope_roles。
"""
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_scope_roles")
os.environ["SHENHUI_CRM_ENABLED"] = "1"
sys.path.insert(0, str(ROOT / "shenhui_app"))

from flask import request  # noqa: E402
from flask_login import login_user, logout_user  # noqa: E402
from werkzeug.exceptions import HTTPException  # noqa: E402

from app import create_app, init_db  # noqa: E402
from domain import customer_pool as pool_rules  # noqa: E402
from extensions import db  # noqa: E402
from models import Customer, Dept, Role, User  # noqa: E402
from utils.scope import apply_scope, get_scoped_or_404, in_scope  # noqa: E402

NO = "SR-"


class ScopeRolesBase(unittest.TestCase):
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
    def _seed(cls):
        cls._clean()
        cls.d1 = cls._dept(NO + "一号部", 61)
        cls.d2 = cls._dept(NO + "二号部", 62)
        cls.d3 = cls._dept(NO + "三部", 63)
        cls.u_super = cls._user("sr_super", "超管", "超级管理员", None)
        cls.u_gm = cls._user("sr_gm", "总经理", "总经理", cls.d1)
        cls.u_mgr1 = cls._user("sr_mgr1", "一部经理", "部门经理", cls.d1)
        cls.u_mgr2 = cls._user("sr_mgr2", "二部经理", "部门经理", cls.d2)
        cls.u_staff1 = cls._user("sr_staff1", "一部员工", "员工", cls.d1)
        cls.u_staff2 = cls._user("sr_staff2", "二部员工", "员工", cls.d2)
        cls.c1 = cls._customer("C1", cls.u_staff1, cls.d1)
        cls.c2 = cls._customer("C2", cls.u_staff2, cls.d2)
        cls.c3 = cls._customer("C3", cls.u_staff2, cls.d3)

    @classmethod
    def _dept(cls, name, sort):
        row = Dept.query.filter_by(name=name).first()
        if row is None:
            row = Dept(name=name, sort=sort, dept_type="sales")
            db.session.add(row)
            db.session.commit()
        return row

    @classmethod
    def _user(cls, username, real_name, role_name, dept):
        role = Role.query.filter_by(name=role_name).first()
        if role is None:
            role = Role(name=role_name)
            db.session.add(role)
            db.session.commit()
        row = User.query.filter_by(username=username).first()
        if row is None:
            row = User(username=username, real_name=real_name, password_hash="x")
            db.session.add(row)
        row.real_name = real_name
        row.role_id = role.id
        row.dept_id = dept.id if dept else None
        row.status = "启用"
        row.must_change_password = False
        db.session.commit()
        return row

    @classmethod
    def _customer(cls, no, owner, dept):
        row = Customer.query.filter_by(customer_no=NO + no).first()
        if row is None:
            row = Customer(customer_no=NO + no, name=NO + no, std_name=NO + no)
            db.session.add(row)
        row.owner_id = owner.id
        row.owner_name = owner.real_name
        row.dept_id = dept.id
        row.pool_status = pool_rules.PRIVATE
        row.stage = "线索"
        db.session.commit()
        return db.session.get(Customer, row.id)

    @classmethod
    def _clean(cls):
        ids = [c.id for c in Customer.query.filter(
            Customer.customer_no.like(NO + "%")).all() if c.id]
        if ids:
            Customer.query.filter(Customer.id.in_(ids)).delete(
                synchronize_session=False)
            db.session.commit()

    def setUp(self):
        db.session.rollback()

    # ------------------------------------------------------------ 助手
    def as_user(self, user):
        """在请求上下文里以指定用户身份执行（apply_scope/in_scope 依赖 current_user）。"""
        self._req = self.app.test_request_context("/")
        self._req.push()
        logout_user()
        login_user(db.session.get(User, user.id), force=True)
        self.assertTrue(request)
        return self

    def tearDown(self):
        try:
            logout_user()
        finally:
            if getattr(self, "_req", None) is not None:
                self._req.pop()
                self._req = None

    def visible_nos(self):
        rows = apply_scope(Customer.query, Customer).all()
        return sorted(r.customer_no.replace(NO, "") for r in rows)


class TestApplyScopeByRole(ScopeRolesBase):
    def test_01_super_sees_all(self):
        self.as_user(self.u_super)
        self.assertEqual(self.visible_nos(), ["C1", "C2", "C3"])

    def test_02_gm_sees_all_departments(self):
        """总经理不受本部门限制（D94 的核心断言）。"""
        self.as_user(self.u_gm)
        self.assertEqual(self.visible_nos(), ["C1", "C2", "C3"])

    def test_03_manager_sees_own_department_only(self):
        self.as_user(self.u_mgr1)
        self.assertEqual(self.visible_nos(), ["C1"])
        self.as_user(self.u_mgr2)
        self.assertEqual(self.visible_nos(), ["C2"], "二部经理只应看到二部客户")
        # 注意：C3 的 dept 是三号部、owner 是二部员工，部门过滤按 dept 判定
        # 因此二部经理看不到它（数据归属以 dept_id 为准，与 CRM 口径一致）

    def test_04_staff_sees_own_only(self):
        self.as_user(self.u_staff1)
        self.assertEqual(self.visible_nos(), ["C1"])
        self.as_user(self.u_staff2)
        self.assertEqual(self.visible_nos(), ["C2", "C3"])


class TestInScopeByRole(ScopeRolesBase):
    def test_05_gm_can_reach_other_department_object(self):
        self.as_user(self.u_gm)
        self.assertTrue(in_scope(self.c3), "总经理应能触达其它部门对象")
        self.assertIs(get_scoped_or_404(Customer, self.c3.id).id, self.c3.id)

    def test_06_super_can_reach_any_object(self):
        self.as_user(self.u_super)
        self.assertTrue(in_scope(self.c2))

    def test_07_manager_and_staff_are_blocked_cross_department(self):
        self.as_user(self.u_mgr1)
        self.assertFalse(in_scope(self.c2), "一部经理不得触达二部客户")
        with self.assertRaises(HTTPException) as ctx:
            get_scoped_or_404(Customer, self.c2.id)
        self.assertEqual(ctx.exception.code, 403)

        self.as_user(self.u_staff1)
        self.assertFalse(in_scope(self.c2), "员工不得触达未负责的客户")

    def test_08_missing_object_still_404(self):
        self.as_user(self.u_gm)
        with self.assertRaises(HTTPException) as ctx:
            get_scoped_or_404(Customer, 10 ** 9)
        self.assertEqual(ctx.exception.code, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
