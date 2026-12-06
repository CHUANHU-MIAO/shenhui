"""D63 回归：公共池客户完整档案对销售员工关闭（V1.3 §5.1）。"""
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
from domain.context import MANAGER, STAFF, PermissionContext  # noqa: E402
from extensions import db  # noqa: E402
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
            pub.pool_status = "public"
            pub.owner_id = None
            pub.dept_id = None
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
    def test_public_pool_archive_closed_to_all_roles_by_default(self):
        """公共池客户：默认白名单为空 → 任何角色都拿不到完整档案（fail-closed）。"""
        with self.app.app_context():
            pub = db.session.get(Customer, self.pub_id)
            for role in (STAFF, "manager", "gm", "super", "anon"):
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

    def test_edit_form_denied_for_manager_of_original_dept(self):
        """即便公共池客户残留了 dept_id（历史数据/导入异常），原部门经理也不得编辑。

        D66 之后释放会清 `dept_id`，所以这里**手工造**出残留态，验证
        `can_edit_customer` 的「公共池一律不可编辑」短路是**不依赖数据自洽**的
        纵深防御；用例结束必须复原，否则会在库里留下 public+dept 的假数据，
        让「非私有客户无归属部门」这条不变量在测试库层面失真。
        """
        with self.app.app_context():
            pub = db.session.get(Customer, self.pub_id)
            self.assertIsNone(pub.dept_id, "前置：D66 之后公共池客户本就没有部门")
            pub.dept_id = self.dept_id           # 模拟历史残留
            db.session.commit()
            try:
                ctx = PermissionContext.build(user_id=self.user_id,
                                              dept_id=self.dept_id, role=MANAGER)
                self.assertFalse(can_edit_customer(pub, ctx))
            finally:
                pub.dept_id = None
                db.session.commit()

    def test_edit_form_of_public_customer_denied_for_super_admin(self):
        """超管也不能经编辑表单拿到公共池客户完整档案。

        D63/D66 之间的一道残余路径：`_scope_allowed` 对超管直通（D42 未收口），
        而编辑表单会渲染税号/地址/备注 —— 只有 §5.1 的 `can_view_full_archive`
        闸门能挡住。口径必须与详情页一致（"任何角色都不开放"）。
        """
        c = self._client(self.super_id)
        r = c.get(f"/customers/{self.pub_id}/edit", follow_redirects=False)
        self.assertIn(r.status_code, (302, 403),
                      "超管打开公共池客户编辑表单必须被拒")
        body = c.get(f"/customers/{self.pub_id}/edit",
                     follow_redirects=True).get_data(as_text=True)
        for needle in ("D63详细地址", "D63内部备注", "D63SECRET"):
            self.assertNotIn(needle, body, f"响应体不得含 {needle}")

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
