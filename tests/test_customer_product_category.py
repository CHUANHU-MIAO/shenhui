"""产品大类（0032，客户答复 §三-10）：建档录入 + 客户列表/公共池快筛。

口径：
* 产品大类只是**客户分类筛分选项**，用于客户池和客户列表快速筛选；
* **不作为成交统计口径**（成交统计仍按 stage/deal 判定）；
* 下拉选项只列当前用户可见范围内实际出现的取值，不暴露范围外数据。
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_customer_product_category")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import Customer, CustomerContact, Dept, User  # noqa: E402
from services import customer_service as svc  # noqa: E402


PREFIX = "产品大类-"
CAT_A = "检测服务"
CAT_B = "设备销售"


class CustomerProductCategoryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        cls._ctx = cls.app.app_context()
        cls._ctx.push()
        init_db()
        admin = User.query.filter_by(username="admin").first()
        admin.must_change_password = False
        db.session.commit()
        dept = Dept.query.order_by(Dept.id).first()
        cls.actor = admin
        cls.dept_id = dept.id
        cls.client = cls.app.test_client()
        # 造两类产品大各一，供下拉与筛选断言
        cls.id_a = cls._create("甲", product_category=CAT_A)
        cls.id_b = cls._create("乙", product_category=CAT_B)
        cls.id_none = cls._create("丙")

    @classmethod
    def tearDownClass(cls):
        try:
            db.session.rollback()
            customer_ids = [
                row.id for row in Customer.query.filter(
                    Customer.name.like(f"{PREFIX}%")
                ).all()
            ]
            if customer_ids:
                # 先清从表（释放/跟进/阶段/协办都会挂外键），再删客户主体
                from models import (CustomerCoOwner, CustomerFollowup,
                                    CustomerStageHistory, CustomerTransfer)
                CustomerTransfer.query.filter(
                    CustomerTransfer.customer_id.in_(customer_ids)
                ).delete(synchronize_session=False)
                CustomerFollowup.query.filter(
                    CustomerFollowup.customer_id.in_(customer_ids)
                ).delete(synchronize_session=False)
                CustomerStageHistory.query.filter(
                    CustomerStageHistory.customer_id.in_(customer_ids)
                ).delete(synchronize_session=False)
                CustomerCoOwner.query.filter(
                    CustomerCoOwner.customer_id.in_(customer_ids)
                ).delete(synchronize_session=False)
                CustomerContact.query.filter(
                    CustomerContact.customer_id.in_(customer_ids)
                ).delete(synchronize_session=False)
                Customer.query.filter(Customer.id.in_(customer_ids)).delete(
                    synchronize_session=False
                )
            db.session.commit()
        finally:
            db.session.remove()
            cls._ctx.pop()

    def setUp(self):
        with self.app.app_context():
            db.session.rollback()

    @classmethod
    def _create(cls, name, **extra):
        data = {
            "name": PREFIX + name,
            "customer_no": "KH-CAT-" + name,
            "stage": "线索",
            "dept_id": cls.dept_id,
        }
        data.update(extra)
        return svc.create_customer(data, cls.actor)[0].id

    def _login(self):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(self.actor.id)
            sess["_fresh"] = True

    def test_01_create_and_update_product_category(self):
        """建档录入产品大类，编辑可改可清空。"""
        with self.app.app_context():
            row = db.session.get(Customer, self.id_a)
            self.assertEqual(row.product_category, CAT_A)

            svc.update_customer(row, {
                "name": row.name,
                "type": row.type,
                "dept_id": self.dept_id,
                "product_category": CAT_B,
            }, self.actor)
            db.session.expire_all()
            self.assertEqual(
                db.session.get(Customer, self.id_a).product_category, CAT_B)

            svc.update_customer(row, {
                "name": row.name,
                "type": row.type,
                "dept_id": self.dept_id,
                "product_category": "",
            }, self.actor)
            db.session.expire_all()
            self.assertEqual(
                db.session.get(Customer, self.id_a).product_category, "")
            # 恢复初始值，避免影响 test_03/test_04 的共享数据断言
            svc.update_customer(row, {
                "name": row.name,
                "type": row.type,
                "dept_id": self.dept_id,
                "product_category": CAT_A,
            }, self.actor)
            db.session.expire_all()

    def test_02_form_field_present(self):
        """建档表单有产品大类输入框，编辑页回填现值。"""
        self._login()
        resp = self.client.get("/customers/new")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn('name="product_category"', body)
        self.assertIn("不作为成交统计口径", body)

        resp = self.client.get(f"/customers/{self.id_b}/edit")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn(f'value="{CAT_B}"', body)

    def test_03_customer_list_filter(self):
        """客户列表按产品大类筛选，只出对应客户。"""
        self._login()
        resp = self.client.get(
            "/customers", query_string={"product_category": CAT_A})
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn(PREFIX + "甲", body)
        self.assertNotIn(PREFIX + "乙", body)
        self.assertIn(f'value="{CAT_A}" selected', body)
        # 下拉选项只含实际出现的取值
        self.assertIn(f'<option value="{CAT_B}"', body)

        resp = self.client.get("/customers")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn(PREFIX + "甲", body)
        self.assertIn(PREFIX + "乙", body)

    def test_04_public_pool_filter(self):
        """公共池按产品大类快筛；下拉选项来自池内实际取值。"""
        with self.app.app_context():
            # 释放乙到公共池（可认领区）
            row = db.session.get(Customer, self.id_b)
            from services import customer_transfer_service as transfer_svc
            transfer_svc.release(row, actor=self.actor,
                                 reason="GIVE_UP", note="产品大类筛选用例")
            db.session.commit()
        self._login()
        resp = self.client.get(
            "/crm/public", query_string={
                "tab": "claimable", "product_category": CAT_B})
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn(PREFIX + "乙", body)
        self.assertIn(f'<option value="{CAT_B}"', body)

        resp = self.client.get(
            "/crm/public", query_string={
                "tab": "claimable", "product_category": CAT_A})
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertNotIn(PREFIX + "乙", body)


if __name__ == "__main__":
    unittest.main(verbosity=2)
