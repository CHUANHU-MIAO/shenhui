"""产品大类选项目录 / 字段管理页签 / 登记确认新增（2026-12-18）。

独立库 runtime_product_category_catalog。
"""
import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_product_category_catalog")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import (Customer, Dept, Permission, ProductCategory, Role,  # noqa: E402
                    RolePermission, User)
from services import customer_service as customer_svc  # noqa: E402
from services import product_category_service as cats  # noqa: E402

U_STAFF = "pcat_staff"
DEPT = "产品大类测试部"


class ProductCategoryCatalogTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        with cls.app.app_context():
            init_db()
            admin = User.query.filter_by(username="admin").first()
            admin.must_change_password = False
            dept = Dept.query.filter_by(name=DEPT).first()
            if dept is None:
                dept = Dept(name=DEPT, dept_type="sales", sort=86)
                db.session.add(dept)
                db.session.commit()
            role = Role.query.filter_by(name="员工").first()
            if role is None:
                role = Role(name="员工")
                db.session.add(role)
                db.session.commit()
            for action in ("view", "edit"):
                rp = RolePermission.query.filter_by(
                    role_id=role.id, module="customer", action=action).first()
                if rp is None:
                    rp = RolePermission(role_id=role.id, module="customer", action=action)
                    db.session.add(rp)
                rp.allowed = True
                perm = Permission.query.filter_by(
                    dept_id=dept.id, module="customer", action=action).first()
                if perm is None:
                    db.session.add(Permission(dept_id=dept.id, module="customer",
                                              action=action, allowed=True))
            staff = User.query.filter_by(username=U_STAFF).first()
            if staff is None:
                staff = User(username=U_STAFF, real_name="产品目录业务员",
                             password_hash="x", must_change_password=False)
                db.session.add(staff)
            staff.real_name = "产品目录业务员"
            staff.dept_id = dept.id
            staff.role_id = role.id
            staff.status = "启用"
            staff.must_change_password = False
            db.session.commit()
            cls.admin_id = admin.id
            cls.admin_name = admin.real_name
            cls.staff_id = staff.id
            cls.staff_name = staff.real_name
            cls.dept_id = dept.id
            cls._wipe()

    @classmethod
    def tearDownClass(cls):
        with cls.app.app_context():
            cls._wipe()

    @classmethod
    def _wipe(cls):
        db.session.rollback()
        Customer.query.filter(Customer.name.like("产品目录测试-%")).delete(
            synchronize_session=False)
        ProductCategory.query.delete()
        db.session.commit()

    def setUp(self):
        with self.app.app_context():
            self._wipe()

    def client(self, user_id):
        c = self.app.test_client()
        with c.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(user_id)
            sess["_fresh"] = True
        return c

    def _admin_add(self, name):
        return self.client(self.admin_id).post(
            "/customers/fields/product-categories/new", data={"name": name},
            follow_redirects=True)

    def _form(self, **overrides):
        data = {
            "name": "产品目录测试-客户", "type": "企业", "stage": "线索",
            "product_category": "",
        }
        data.update(overrides)
        return data

    def test_01_admin_tab_create_and_creator_recorded(self):
        admin = self.client(self.admin_id)
        page = admin.get("/customers/fields/product-categories")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn("产品大类", html)
        self.assertIn("字段管理", html)

        resp = self._admin_add(" 检测服务 ")
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            row = ProductCategory.query.filter_by(name="检测服务").first()
            self.assertIsNotNone(row)
            self.assertEqual(row.created_by_id, self.admin_id)
            self.assertEqual(row.created_by_name, self.admin_name)
            self.assertEqual(row.source, cats.SOURCE_ADMIN)
        page = admin.get("/customers/fields/product-categories").get_data(as_text=True)
        self.assertIn("检测服务", page)
        self.assertIn(self.admin_name, page)
        self.assertIn("管理员维护", page)

        # 重名（含首尾空白归一后）拒绝
        resp = self._admin_add(" 检测服务 ")
        self.assertIn("已存在", resp.get_data(as_text=True))
        with self.app.app_context():
            self.assertEqual(ProductCategory.query.filter_by(name="检测服务").count(), 1)

    def test_02_staff_readonly_and_form_picker_data(self):
        self._admin_add("检测服务")
        staff = self.client(self.staff_id)
        page = staff.get("/customers/fields/product-categories")
        self.assertEqual(page.status_code, 200)
        body = page.get_data(as_text=True)
        self.assertIn("检测服务", body)
        # 非管理员不渲染新增/维护表单，POST 403
        self.assertNotIn("action=\"/customers/fields/product-categories/new\"", body)
        resp = staff.post("/customers/fields/product-categories/new",
                          data={"name": "越权大类"})
        self.assertEqual(resp.status_code, 403)
        with self.app.app_context():
            self.assertIsNone(ProductCategory.query.filter_by(name="越权大类").first())

        form = staff.get("/customers/new").get_data(as_text=True)
        self.assertIn('data-category-picker', form)
        self.assertIn('id="productCategoryData"', form)
        m = re.search(
            r'<script type="application/json" id="productCategoryData">(.*?)</script>',
            form, re.S)
        self.assertIsNotNone(m)
        payload = json.loads(m.group(1))
        self.assertIn("检测服务", payload["options"])
        self.assertIn("product-category-picker.js", form)

    def test_03_new_value_requires_confirm_then_adds_with_staff_creator(self):
        staff = self.client(self.staff_id)
        # 未确认：拒绝保存，客户与选项都不新增
        resp = staff.post("/customers/new", data=self._form(
            name="产品目录测试-未确认", product_category="新品类X"))
        self.assertEqual(resp.status_code, 200)
        self.assertIn("请确认是否新增", resp.get_data(as_text=True))
        with self.app.app_context():
            self.assertIsNone(Customer.query.filter_by(name="产品目录测试-未确认").first())
            self.assertIsNone(ProductCategory.query.filter_by(name="新品类X").first())

        # 确认：保存客户 + 选项入库，添加人是当前业务员
        resp = staff.post("/customers/new", data=self._form(
            name="产品目录测试-已确认", product_category="新品类X",
            confirm_add_product_category="1"))
        self.assertEqual(resp.status_code, 302)
        with self.app.app_context():
            c = Customer.query.filter_by(name="产品目录测试-已确认").first()
            self.assertIsNotNone(c)
            self.assertEqual(c.product_category, "新品类X")
            row = ProductCategory.query.filter_by(name="新品类X").first()
            self.assertIsNotNone(row)
            self.assertEqual(row.created_by_id, self.staff_id)
            self.assertEqual(row.created_by_name, self.staff_name)
            self.assertEqual(row.source, cats.SOURCE_SALES)

        admin_page = self.client(self.admin_id).get(
            "/customers/fields/product-categories").get_data(as_text=True)
        self.assertIn("新品类X", admin_page)
        self.assertIn(self.staff_name, admin_page)
        self.assertIn("业务员新增", admin_page)

    def test_04_existing_option_needs_no_confirm(self):
        self._admin_add("检测服务")
        staff = self.client(self.staff_id)
        resp = staff.post("/customers/new", data=self._form(
            name="产品目录测试-已有选项", product_category="检测服务"))
        self.assertEqual(resp.status_code, 302)
        with self.app.app_context():
            c = Customer.query.filter_by(name="产品目录测试-已有选项").first()
            self.assertEqual(c.product_category, "检测服务")
            row = ProductCategory.query.filter_by(name="检测服务").first()
            self.assertEqual(row.created_by_id, self.admin_id)
            self.assertEqual(row.source, cats.SOURCE_ADMIN)

    def test_05_disabled_option_rejected_for_new_but_existing_value_kept(self):
        self._admin_add("检测服务")
        staff = self.client(self.staff_id)
        resp = staff.post("/customers/new", data=self._form(
            name="产品目录测试-停用前", product_category="检测服务"))
        self.assertEqual(resp.status_code, 302)
        with self.app.app_context():
            row = ProductCategory.query.filter_by(name="检测服务").first()
            pid = row.id
        admin = self.client(self.admin_id)
        resp = admin.post(f"/customers/fields/product-categories/{pid}/toggle",
                          follow_redirects=True)
        self.assertIn("停用", resp.get_data(as_text=True))
        with self.app.app_context():
            self.assertEqual(db.session.get(ProductCategory, pid).status, "停用")
        # 新客户不能选已停用选项
        resp = staff.post("/customers/new", data=self._form(
            name="产品目录测试-停用后", product_category="检测服务"))
        self.assertEqual(resp.status_code, 200)
        self.assertIn("已停用", resp.get_data(as_text=True))
        with self.app.app_context():
            self.assertIsNone(Customer.query.filter_by(name="产品目录测试-停用后").first())
            # 已填该值的历史客户未改动时允许保留
            self.assertEqual(
                cats.resolve_for_customer("检测服务", db.session.get(User, self.staff_id),
                                          confirmed=False, current_value="检测服务"),
                "检测服务")

    def test_06_rename_cascades_and_delete_only_unused(self):
        self._admin_add("旧大类")
        with self.app.app_context():
            admin = db.session.get(User, self.admin_id)
            customer_svc.create_customer({
                "name": "产品目录测试-重命名", "customer_no": "KH-PCAT-RENAME",
                "stage": "线索", "dept_id": self.dept_id,
                "product_category": "旧大类",
            }, admin)
            row = ProductCategory.query.filter_by(name="旧大类").first()
            pid = row.id
        admin = self.client(self.admin_id)
        resp = admin.post(f"/customers/fields/product-categories/{pid}/edit",
                          data={"name": "新大类"}, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            self.assertEqual(db.session.get(ProductCategory, pid).name, "新大类")
            c = Customer.query.filter_by(name="产品目录测试-重命名").first()
            self.assertEqual(c.product_category, "新大类")
        # 已使用不能删除
        resp = admin.post(f"/customers/fields/product-categories/{pid}/delete",
                          follow_redirects=True)
        self.assertIn("不能删除", resp.get_data(as_text=True))
        with self.app.app_context():
            self.assertIsNotNone(db.session.get(ProductCategory, pid))

        # 未使用可删除
        self._admin_add("空大类")
        with self.app.app_context():
            empty_id = ProductCategory.query.filter_by(name="空大类").first().id
        resp = admin.post(f"/customers/fields/product-categories/{empty_id}/delete",
                          follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            self.assertIsNone(db.session.get(ProductCategory, empty_id))


if __name__ == "__main__":
    unittest.main(verbosity=2)
