"""PermissionContext 与 customer_scope 单元测试。

覆盖：
- role_of 角色判定
- 四级数据范围（总经理/部门经理/员工/协办人）
- 公共池/锁定客户可见性
- 业务动作权限（编辑、跟进、移交、审批）
- PermissionGrant 动态授权扩展
- 系统管理员不参与业务操作
"""
import os
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

# setup_env 会先清掉外部继承的 SHENHUI_CRM_ENABLED，随后由本文件显式打开。
setup_env("runtime_scope_test")
os.environ["SHENHUI_CRM_ENABLED"] = "1"
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from config import SUPER_ADMIN  # noqa: E402
from domain.context import GM, MANAGER, STAFF, SUPER, PermissionCode, PermissionContext, role_of  # noqa: E402
from extensions import db  # noqa: E402
from models import (Customer, CustomerCoOwner, Dept, PermissionGrant, Role, User,
                    set_setting)  # noqa: E402
from utils import customer_scope as scope  # noqa: E402
from utils.context_factory import build_permission_context  # noqa: E402


class CustomerScopeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        # 夹具对象跨用例复用，必须让应用上下文（以及 SQLAlchemy session）
        # 活到 tearDownClass，否则 setUpClass 一退出 ORM 对象就全部脱管。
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

    def setUp(self):
        # 每个用例从干净授权状态开始：否则上一个用例的 view.all 授权会
        # 泄漏到后续用例，重复插入还会撞 uq_permission_grant_subject。
        # 只清本夹具涉及的用户授权，不做全表删除。
        db.session.rollback()
        uids = [
            self.u_staff.id, self.u_coowner.id, self.u_manager.id,
            self.u_gm.id, self.u_super.id, self.u_outsider.id,
        ]
        PermissionGrant.query.filter(
            PermissionGrant.subject_type == "user",
            PermissionGrant.subject_id.in_(uids),
        ).delete(synchronize_session=False)
        db.session.commit()

    @classmethod
    def _seed(cls):
        # 幂等清理
        CustomerCoOwner.query.delete()
        Customer.query.filter(Customer.customer_no.like("SCOPE-%")).delete(synchronize_session=False)
        PermissionGrant.query.delete()
        db.session.commit()

        # 角色
        cls.r_staff = Role.query.filter_by(name="员工").first() or Role(name="员工")
        cls.r_manager = Role.query.filter_by(name="部门经理").first() or Role(name="部门经理")
        cls.r_gm = Role.query.filter_by(name="总经理").first() or Role(name="总经理")
        cls.r_super = Role.query.filter_by(name=SUPER_ADMIN).first() or Role(name=SUPER_ADMIN)
        db.session.add_all([cls.r_staff, cls.r_manager, cls.r_gm, cls.r_super])
        db.session.commit()

        # 部门
        cls.dept_sales = Dept.query.filter_by(name="销售一部").first()
        if cls.dept_sales is None:
            cls.dept_sales = Dept(name="销售一部", dept_type="sales")
            db.session.add(cls.dept_sales)
        cls.dept_sales2 = Dept.query.filter_by(name="销售二部").first()
        if cls.dept_sales2 is None:
            cls.dept_sales2 = Dept(name="销售二部", dept_type="sales")
            db.session.add(cls.dept_sales2)
        cls.dept_finance = Dept.query.filter_by(name="财务部").first()
        if cls.dept_finance is None:
            cls.dept_finance = Dept(name="财务部", dept_type="finance")
            db.session.add(cls.dept_finance)
        db.session.commit()

        # 用户
        cls.u_staff = cls._ensure_user("scope_staff", "员工A", cls.dept_sales.id, cls.r_staff.id)
        cls.u_coowner = cls._ensure_user("scope_coowner", "协办B", cls.dept_sales.id, cls.r_staff.id)
        cls.u_manager = cls._ensure_user("scope_manager", "经理A", cls.dept_sales.id, cls.r_manager.id)
        cls.u_gm = cls._ensure_user("scope_gm", "总经理", cls.dept_finance.id, cls.r_gm.id)
        cls.u_super = cls._ensure_user("scope_super", "超管", cls.dept_finance.id, cls.r_super.id)
        cls.u_outsider = cls._ensure_user(
            "scope_outsider", "财务员工", cls.dept_finance.id, cls.r_staff.id)

        # 客户
        cls.c_private = Customer(
            customer_no="SCOPE-0001", name="私有客户",
            std_name="私有客户",
            owner_id=cls.u_staff.id, dept_id=cls.dept_sales.id,
            pool_status="private", stage="线索",
        )
        cls.c_public = Customer(
            customer_no="SCOPE-0002", name="公共池客户",
            std_name="公共池客户",
            owner_id=None, dept_id=None,
            pool_status="public", stage="线索",
        )
        cls.c_locked = Customer(
            customer_no="SCOPE-0003", name="锁定客户",
            std_name="锁定客户",
            owner_id=None, dept_id=None,
            pool_status="locked", stage="线索",
        )
        cls.c_other_dept = Customer(
            customer_no="SCOPE-0004", name="二部客户",
            std_name="二部客户",
            owner_id=None, dept_id=cls.dept_sales2.id,
            pool_status="private", stage="线索",
        )
        db.session.add_all([cls.c_private, cls.c_public, cls.c_locked, cls.c_other_dept])
        db.session.commit()

        # 协办关系
        db.session.add(CustomerCoOwner(
            customer_id=cls.c_private.id, user_id=cls.u_coowner.id,
            status="active", added_at=datetime.now()
        ))
        db.session.commit()

    @classmethod
    def _ensure_user(cls, username, real_name, dept_id, role_id):
        user = User.query.filter_by(username=username).first()
        if user is None:
            user = User(
                username=username, real_name=real_name, dept_id=dept_id,
                role_id=role_id, password_hash="x", status="启用",
            )
            db.session.add(user)
            db.session.commit()
        return user

    # ------------------------------------------------------------------ 基础
    def test_role_of(self):
        self.assertEqual(role_of(self.u_staff), STAFF)
        self.assertEqual(role_of(self.u_manager), MANAGER)
        self.assertEqual(role_of(self.u_gm), GM)
        self.assertEqual(role_of(self.u_super), SUPER)
        self.assertEqual(role_of(None), "anon")

    def test_context_from_user_loads_grants(self):
        # 给员工一个动态授权
        grant = PermissionGrant(
            subject_type="user", subject_id=self.u_staff.id,
            permission_code=PermissionCode.CUSTOMER_VIEW_ALL,
            enabled=True,
        )
        db.session.add(grant)
        db.session.commit()
        ctx = build_permission_context(self.u_staff)
        self.assertIn(PermissionCode.CUSTOMER_VIEW_ALL, ctx.grants)

    def test_expired_grant_not_loaded(self):
        grant = PermissionGrant(
            subject_type="user", subject_id=self.u_staff.id,
            permission_code=PermissionCode.CUSTOMER_EDIT_ALL,
            enabled=True,
            expire_at=datetime.now() - timedelta(days=1),
        )
        db.session.add(grant)
        db.session.commit()
        ctx = build_permission_context(self.u_staff)
        self.assertNotIn(PermissionCode.CUSTOMER_EDIT_ALL, ctx.grants)

    # ------------------------------------------------------------------ 数据范围
    def test_staff_sees_own_and_coowned(self):
        ctx = build_permission_context(self.u_staff)
        ids = {c.id for c in scope.customer_query(ctx).all()}
        self.assertIn(self.c_private.id, ids)
        self.assertNotIn(self.c_public.id, ids)
        self.assertNotIn(self.c_locked.id, ids)
        self.assertNotIn(self.c_other_dept.id, ids)

    def test_coowner_sees_but_cannot_edit(self):
        ctx = build_permission_context(self.u_coowner)
        self.assertTrue(scope.customer_visible(self.c_private, ctx))
        self.assertFalse(scope.can_edit_customer(self.c_private, ctx))
        self.assertTrue(scope.can_write_followup(self.c_private, ctx))

    def test_manager_sees_dept_customers(self):
        ctx = build_permission_context(self.u_manager)
        ids = {c.id for c in scope.customer_query(ctx).all()}
        self.assertIn(self.c_private.id, ids)
        self.assertNotIn(self.c_other_dept.id, ids)

    def test_gm_sees_all_sales(self):
        ctx = build_permission_context(self.u_gm)
        ids = {c.id for c in scope.customer_query(ctx).all()}
        self.assertIn(self.c_private.id, ids)
        self.assertIn(self.c_other_dept.id, ids)

    def test_public_pool_visible_to_sales_staff(self):
        ctx = build_permission_context(self.u_staff)
        query = scope.customer_query(ctx, include_public=True)
        ids = {c.id for c in query.all()}
        self.assertIn(self.c_public.id, ids)

    def test_public_pool_hidden_by_default(self):
        """include_public=False（默认）时，私有客户列表不混入公共池。"""
        ctx = build_permission_context(self.u_staff)
        ids = {c.id for c in scope.customer_query(ctx).all()}
        self.assertIn(self.c_private.id, ids)
        self.assertNotIn(self.c_public.id, ids)

    def test_manager_sees_public_when_enabled(self):
        """公共池不看归属：部门经理在 include_public=True 时也能看到。"""
        ctx = build_permission_context(self.u_manager)
        ids = {c.id for c in scope.customer_query(ctx, include_public=True).all()}
        self.assertIn(self.c_public.id, ids)
        self.assertNotIn(self.c_locked.id, ids)

    def test_locked_pool_query_only_for_gm_and_super(self):
        """locked 在查询层也只对 GM/SUPER 开放，且必须显式 include_locked。"""
        for ctx in (build_permission_context(self.u_staff),
                    build_permission_context(self.u_manager)):
            ids = {c.id for c in scope.customer_query(
                ctx, include_public=True, include_locked=True).all()}
            self.assertNotIn(self.c_locked.id, ids)

        for ctx in (build_permission_context(self.u_gm),
                    build_permission_context(self.u_super)):
            ids = {c.id for c in scope.customer_query(
                ctx, include_public=True, include_locked=True).all()}
            self.assertIn(self.c_locked.id, ids)

    def test_public_pool_hidden_from_non_sales(self):
        """公共池只对销售条线开放；非销售部门用户看不到。"""
        set_setting("crm_sales_depts", str(self.dept_sales.id))
        db.session.commit()
        try:
            ctx = build_permission_context(self.u_outsider)
            self.assertFalse(ctx.in_sales_scope())
            ids = {c.id for c in scope.customer_query(ctx, include_public=True).all()}
            self.assertNotIn(self.c_public.id, ids)
        finally:
            set_setting("crm_sales_depts", "")
            db.session.commit()

    def test_anon_sees_no_customer(self):
        """匿名上下文 fail-closed：公共池也不能对未登录请求开放。"""
        ctx = PermissionContext()
        self.assertFalse(ctx.in_sales_scope())
        self.assertEqual(
            scope.customer_query(ctx, include_public=True, include_locked=True).count(), 0)
        self.assertFalse(scope.customer_visible(self.c_public, ctx))
        self.assertFalse(scope.customer_visible(self.c_private, ctx))

    def test_locked_pool_only_for_gm_and_super(self):
        ctx_staff = build_permission_context(self.u_staff)
        ctx_gm = build_permission_context(self.u_gm)
        ctx_super = build_permission_context(self.u_super)
        self.assertFalse(scope.customer_visible(self.c_locked, ctx_staff))
        self.assertTrue(scope.customer_visible(self.c_locked, ctx_gm))
        self.assertTrue(scope.customer_visible(self.c_locked, ctx_super))

        # 动态授权 customer.view.all 也不能绕过总经理锁定。
        db.session.add(PermissionGrant(
            subject_type="user", subject_id=self.u_staff.id,
            permission_code=PermissionCode.CUSTOMER_VIEW_ALL, enabled=True,
        ))
        db.session.commit()
        ctx_grant = build_permission_context(self.u_staff)
        self.assertTrue(ctx_grant.has_grant(PermissionCode.CUSTOMER_VIEW_ALL))
        self.assertFalse(scope.customer_visible(self.c_locked, ctx_grant))

    # ------------------------------------------------------------------ 业务动作
    def test_staff_cannot_transfer(self):
        ctx = build_permission_context(self.u_staff)
        self.assertFalse(scope.can_transfer(self.c_private, ctx))

    def test_manager_can_transfer_within_dept(self):
        ctx = build_permission_context(self.u_manager)
        self.assertTrue(scope.can_transfer(self.c_private, ctx))
        self.assertFalse(scope.can_transfer(self.c_other_dept, ctx))

    def test_super_participates_in_business(self):
        """有意翻转：原用例 ``test_super_does_not_participate_business`` 的断言编码的
        是 2026-12-08 之前的旧口径「超管不参与业务操作」。

        2026-12-08 客户裁定：超管参与业务、拥有最高权限、不受部门限制（含删除客户），
        故参与判定与全部业务动作闸门对超管一律放行。
        """
        ctx = build_permission_context(self.u_super)
        self.assertTrue(ctx.can_participate_business())
        self.assertTrue(scope.can_edit_customer(self.c_private, ctx))
        self.assertTrue(scope.can_transfer(self.c_private, ctx))
        self.assertTrue(scope.can_release_or_lock(ctx))
        self.assertTrue(scope.can_delete_customer(ctx))
        self.assertTrue(scope.can_approve_claim(ctx, self.u_staff))
        self.assertTrue(scope.can_create_relation(self.c_private, self.c_other_dept, ctx),
                        "超管跨部门建关联亦允许")

    # ------------------------------------------------------------------ PermissionGrant 扩展
    def test_staff_with_view_all_grant_sees_all(self):
        grant = PermissionGrant(
            subject_type="user", subject_id=self.u_staff.id,
            permission_code=PermissionCode.CUSTOMER_VIEW_ALL,
            enabled=True,
        )
        db.session.add(grant)
        db.session.commit()
        ctx = build_permission_context(self.u_staff)
        ids = {c.id for c in scope.customer_query(ctx).all()}
        self.assertIn(self.c_other_dept.id, ids)

    def test_staff_with_transfer_grant_can_transfer_in_dept(self):
        grant = PermissionGrant(
            subject_type="user", subject_id=self.u_staff.id,
            permission_code=PermissionCode.CUSTOMER_TRANSFER,
            enabled=True,
        )
        db.session.add(grant)
        db.session.commit()
        ctx = build_permission_context(self.u_staff)
        self.assertTrue(scope.can_transfer(self.c_private, ctx))
        self.assertFalse(scope.can_transfer(self.c_other_dept, ctx, cross_dept=True))

    # ------------------------------------------------------------------ 旧接口兼容
    def test_visible_customer_query_compat(self):
        ids = {c.id for c in scope.visible_customer_query(self.u_staff).all()}
        self.assertIn(self.c_private.id, ids)

    def test_customer_visible_or_404_compat(self):
        customer = scope.customer_visible_or_404(self.c_private.id, self.u_staff)
        self.assertEqual(customer.id, self.c_private.id)

    def test_can_release_or_lock_compat(self):
        self.assertTrue(scope.can_release_or_lock(self.u_gm))
        self.assertFalse(scope.can_release_or_lock(self.u_staff))

    def test_can_approve_claim_compat(self):
        self.assertTrue(scope.can_approve_claim(self.u_gm, self.u_staff))
        self.assertTrue(scope.can_approve_claim(self.u_manager, self.u_staff))
        self.assertFalse(scope.can_approve_claim(self.u_staff, self.u_staff))


if __name__ == "__main__":
    unittest.main()
