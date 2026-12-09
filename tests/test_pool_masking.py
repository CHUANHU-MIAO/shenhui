"""公共池脱敏回归：完整档案对销售员工/部门经理关闭（V1.3 §5.1），
A2 裁定（2026-12-08）后对总经理与超管开放。"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_pool_masking")
# 本用例要走「跳回公共池列表」的引导路径，故显式打开 CRM（在 setup_env 之后设，
# 避免被它清除污染变量时一起清掉）。
os.environ["SHENHUI_CRM_ENABLED"] = "1"
sys.path.insert(0, str(ROOT / "shenhui_app"))

import unittest  # noqa: E402

from app import create_app, init_db  # noqa: E402
from domain.context import GM, MANAGER, STAFF, SUPER, PermissionContext  # noqa: E402
from extensions import db  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402
from models import Customer, Dept, Permission, Role, User  # noqa: E402
from utils.customer_scope import (PUBLIC_DETAIL_DENIED_MESSAGE,  # noqa: E402
                                 can_edit_customer, can_view_full_archive,
                                 customer_visible)


class PoolMaskingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        with cls.app.app_context():
            init_db()
            role = Role.query.filter_by(name="员工").first() or Role(name="员工")
            db.session.add(role)
            dept = Dept.query.filter_by(name="D63部").first()
            if dept is None:
                dept = Dept(name="D63部", dept_type="sales")
                db.session.add(dept)
            db.session.flush()
            for action in ("view", "edit"):
                if not Permission.query.filter_by(
                        dept_id=dept.id, module="customer",
                        action=action, allowed=True).first():
                    db.session.add(Permission(dept_id=dept.id, module="customer",
                                              action=action, allowed=True))
            db.session.commit()
            u = User.query.filter_by(username="d63_staff").first()
            if u is None:
                u = User(username="d63_staff", real_name="D63员工", dept_id=dept.id,
                         role_id=role.id, password_hash="x", status="启用")
                db.session.add(u)
                db.session.commit()
            pub = Customer.query.filter_by(customer_no="D63-PUB").first()
            if pub is None:
                pub = Customer(customer_no="D63-PUB", name="D63公共池客户",
                               std_name="D63公共池客户", owner_id=None, dept_id=None,
                               pool_status="public", stage="意向",
                               address="D63详细地址", remark="D63内部备注",
                               tax_no="D63SECRET", release_reason="NO_DEMAND")
                db.session.add(pub)
            # 每次运行都把池客户复位到 D66 口径（public 无归属），
            # 否则历史运行留下的 dept_id 会跨次污染用例。
            # D80：先清 dept 再切 public，避免 flush 时 public+dept 触发 CHECK
            pub.dept_id = None
            pub.owner_id = None
            pub.pool_status = "public"
            own = Customer.query.filter_by(customer_no="D63-OWN").first()
            if own is None:
                own = Customer(customer_no="D63-OWN", name="D63自有客户",
                               std_name="D63自有客户", owner_id=u.id, dept_id=dept.id,
                               pool_status="private", stage="线索", address="D63自有地址")
                db.session.add(own)
            # 超管账号：验证「公共池完整档案对任何角色都不开放」在编辑表单上同样成立
            # （超管在 _scope_allowed 里直通，只有 §5.1 闸门能挡）
            super_role = Role.query.filter_by(name="超级管理员").first()
            if super_role is None:
                super_role = Role(name="超级管理员")
                db.session.add(super_role)
                db.session.flush()
            sup = User.query.filter_by(username="d63_super").first()
            if sup is None:
                sup = User(username="d63_super", real_name="D63超管", dept_id=dept.id,
                           role_id=super_role.id, password_hash="x", status="启用",
                           must_change_password=False)
                db.session.add(sup)
            db.session.commit()
            cls.super_id = sup.id
            cls.pub_id, cls.own_id = pub.id, own.id
            cls.user_id, cls.dept_id = u.id, dept.id

    def _client(self, uid=None):
        c = self.app.test_client()
        with c.session_transaction() as s:
            s["_user_id"] = str(uid or self.user_id)
            s["_fresh"] = True
        return c

    # ---------- 纯函数层 ----------
    def test_public_pool_archive_open_to_gm_and_super_only(self):
        """A2 客户裁定（2026-12-08）：完整档案对**总经理与超管**开放，
        部门经理 / 员工 / 匿名仍然 fail-closed（V1.3 §5.1）。

        本用例替代了 D63 时期「任何角色都不开放」的断言：那条断言编码的是
        A2 澄清**之前**的安全默认口径，客户已明确裁定放开总经理与超管。
        """
        with self.app.app_context():
            pub = db.session.get(Customer, self.pub_id)
            for role in (GM, SUPER):
                ctx = PermissionContext.build(user_id=self.user_id,
                                              dept_id=self.dept_id, role=role)
                self.assertTrue(can_view_full_archive(pub, ctx), role)
            for role in (MANAGER, STAFF, "anon"):
                ctx = PermissionContext.build(user_id=self.user_id,
                                              dept_id=self.dept_id, role=role)
                self.assertFalse(can_view_full_archive(pub, ctx), role)
            self.assertFalse(can_view_full_archive(pub, None), "无上下文必须 fail-closed")

    def test_private_customer_archive_unaffected(self):
        with self.app.app_context():
            own = db.session.get(Customer, self.own_id)
            ctx = PermissionContext.build(user_id=self.user_id, dept_id=self.dept_id,
                                          role=STAFF)
            self.assertTrue(can_view_full_archive(own, ctx))

    # ---------- HTTP 层 ----------
    def test_staff_public_pool_detail_is_masked(self):
        """V1.3 §5.1：员工不得经详情页拿到公共池客户的税号/地址/备注。"""
        c = self._client()
        r = c.get(f"/customers/{self.pub_id}", follow_redirects=False)
        self.assertIn(r.status_code, (302, 403))
        body = c.get(f"/customers/{self.pub_id}", follow_redirects=True).get_data(as_text=True)
        for needle in ("D63详细地址", "D63内部备注", "D63SECRET"):
            self.assertNotIn(needle, body, f"响应体不得含 {needle}")
        self.assertIn("公共池客户", body)

    def test_staff_own_private_detail_still_full(self):
        c = self._client()
        r = c.get(f"/customers/{self.own_id}")
        self.assertEqual(r.status_code, 200)
        self.assertIn("D63自有地址", r.get_data(as_text=True))

    def test_staff_public_pool_followup_export_denied(self):
        c = self._client()
        r = c.get(f"/customers/{self.pub_id}/followups/export", follow_redirects=False)
        self.assertEqual(r.status_code, 403)

    def test_public_pool_list_still_masked_and_reachable(self):
        """池列表可访问（引导目标），且不含敏感字段。"""
        c = self._client()
        r = c.get("/crm/public")
        self.assertEqual(r.status_code, 200)
        body = r.get_data(as_text=True)
        for needle in ("D63详细地址", "D63内部备注", "D63SECRET"):
            self.assertNotIn(needle, body)

    def test_visibility_still_true_for_pool_list(self):
        """脱敏不等于不可见：customer_visible 仍为 True（池列表依赖它）。"""
        with self.app.app_context():
            pub = db.session.get(Customer, self.pub_id)
            ctx = PermissionContext.build(user_id=self.user_id, dept_id=self.dept_id,
                                          role=STAFF)
            self.assertTrue(customer_visible(pub, ctx))
            # 与「完整档案」区分开：可见但不可开档案
            self.assertFalse(can_view_full_archive(pub, ctx))

    # ---------- D63 复审补强：Codex 指出的另两条可达路径 ----------
    def test_edit_form_of_public_customer_is_denied(self):
        """编辑表单会渲染税号/地址/备注，必须与详情同口径关闭。

        原缺口：can_edit_customer 只判归属，持 customer.edit.all 授权的
        员工或原归属部门的经理都能渲染完整表单（释放不清 dept_id → D66）。
        现在编辑路由与详情共用 §5.1 闸门：CRM 模式下 302 回公共池列表
        （与详情一致），非 CRM 模式 403 —— 两种都算「拒绝」。
        """
        c = self._client()
        r = c.get(f"/customers/{self.pub_id}/edit", follow_redirects=False)
        self.assertIn(r.status_code, (302, 403))
        body = c.get(f"/customers/{self.pub_id}/edit",
                     follow_redirects=True).get_data(as_text=True)
        for needle in ("D63详细地址", "D63内部备注", "D63SECRET"):
            self.assertNotIn(needle, body, f"响应体不得含 {needle}")

    def test_edit_form_denied_even_with_edit_all_grant(self):
        """持 customer.edit.all 授权也不能编辑公共池客户（否则绕过 §5.1）。"""
        with self.app.app_context():
            pub = db.session.get(Customer, self.pub_id)
            from domain.context import PermissionCode
            ctx = PermissionContext.build(
                user_id=self.user_id, dept_id=self.dept_id, role=STAFF,
                grants={PermissionCode.CUSTOMER_EDIT_ALL},
            )
            self.assertTrue(pub.pool_status == "public")
            self.assertFalse(can_edit_customer(pub, ctx))

    def test_public_pool_manager_edit_denied_and_residual_dept_rejected(self):
        """公共池客户：原部门经理不可编辑；public+dept 残留态被 D80 约束拒绝。

        D80 之后「非私有客户不得有归属部门」是库级约束，历史残留态已不可能存在；
        本用例保留两层断言：manager 对无部门的公共池客户仍不可编辑，以及
        手工写 public+dept 会被 CHECK 直接拒绝。
        """
        with self.app.app_context():
            pub = db.session.get(Customer, self.pub_id)
            self.assertIsNone(pub.dept_id, "前置：公共池客户无归属部门")
            ctx = PermissionContext.build(user_id=self.user_id,
                                          dept_id=self.dept_id, role=MANAGER)
            self.assertFalse(can_edit_customer(pub, ctx),
                             "公共池客户即便无部门也不得由原部门经理编辑")
            pub.dept_id = self.dept_id
            with self.assertRaises(IntegrityError, msg="D80：public+dept 必须被库拒绝"):
                db.session.commit()
            db.session.rollback()
            self.assertIsNone(db.session.get(Customer, self.pub_id).dept_id)

    def test_edit_form_of_public_customer_open_for_super_admin(self):
        """A2 裁定后：超管打开公共池客户的**完整档案**（编辑表单）是**预期行为**。

        本用例由 D84 的 `test_edit_form_of_public_customer_denied_for_super_admin`
        **有意翻转**：D84 时期的裁定是「公共池完整档案对任何角色都不开放」，
        于是超管经 `_scope_allowed` 直通时只有 §5.1 闸门能挡；2026-12-08 客户
        裁定「公共池完整档案对总经理与超管开放」后，该闸门对超管放行属正确行为。
        部门经理 / 员工的拦截断言保留在下面两个用例里（口径未变）。
        """
        c = self._client(self.super_id)
        r = c.get(f"/customers/{self.pub_id}/edit", follow_redirects=False)
        self.assertEqual(r.status_code, 200,
                         "A2 之后超管应能打开公共池客户完整档案")
        body = r.get_data(as_text=True)
        self.assertIn("D63SECRET", body)      # 税号：裁定后对超管可见
        self.assertIn("D63详细地址", body)
        self.assertIn("D63内部备注", body)

    def test_manager_public_pool_edit_still_denied_after_a2(self):
        """部门经理不在白名单：公共池客户仍是「名称 + 地区」，编辑表单必须被拒。"""
        with self.app.app_context():
            from models import User
            role = Role.query.filter_by(name="部门经理").first()
            if role is None:
                role = Role(name="部门经理")
                db.session.add(role)
                db.session.commit()
            mgr = User.query.filter_by(username="d63_manager").first()
            if mgr is None:
                mgr = User(username="d63_manager", real_name="D63经理",
                           dept_id=self.dept_id, role_id=role.id,
                           password_hash="x", status="启用", must_change_password=False)
                db.session.add(mgr)
                db.session.commit()
            mgr_id = mgr.id
        c = self._client(mgr_id)
        r = c.get(f"/customers/{self.pub_id}/edit", follow_redirects=False)
        self.assertIn(r.status_code, (302, 403))
        body = c.get(f"/customers/{self.pub_id}/edit",
                     follow_redirects=True).get_data(as_text=True)
        for needle in ("D63详细地址", "D63内部备注", "D63SECRET"):
            self.assertNotIn(needle, body, f"部门经理不得看到 {needle}")

    def test_transfer_page_of_public_customer_is_denied(self):
        """移交页会渲染归属/部门/协办，属完整档案，读路径必须挡。"""
        c = self._client()
        r = c.get(f"/crm/customers/{self.pub_id}/transfer", follow_redirects=False)
        self.assertIn(r.status_code, (403, 404))
        body = r.get_data(as_text=True)
        for needle in ("D63详细地址", "D63内部备注", "D63SECRET"):
            self.assertNotIn(needle, body)


if __name__ == "__main__":
    unittest.main()
