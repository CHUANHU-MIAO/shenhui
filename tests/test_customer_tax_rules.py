"""按客户类型收敛统一社会信用代码/纳税人识别号输入口径。"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_customer_tax_rules")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import Customer, CustomerContact, Dept, User  # noqa: E402
from services import customer_service as svc  # noqa: E402


PREFIX = "税号规则-"


class CustomerTaxRuleTest(unittest.TestCase):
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

    def _create(self, name, **extra):
        data = {
            "name": PREFIX + name,
            "customer_no": "KH-TAX-" + name,
            "stage": "线索",
            "dept_id": self.dept_id,
        }
        data.update(extra)
        customer = svc.create_customer(data, self.actor)[0]
        return customer.id

    def _get(self, cid):
        return db.session.get(Customer, cid)

    def test_enterprise_tax_no_derived_from_credit_code(self):
        with self.app.app_context():
            cid = self._create("企业", type="企业",
                               credit_code=" 91130tax0001 ",
                               tax_no=" hacker-tax ")
            row = self._get(cid)
            self.assertEqual(row.credit_code, "91130tax0001")
            self.assertEqual(row.tax_no, "91130TAX0001")

            svc.update_customer(row, {
                "name": row.name,
                "type": "企业",
                "credit_code": "91130tax0002",
                "tax_no": "still-ignored",
                "dept_id": self.dept_id,
            }, self.actor)
            db.session.expire_all()
            row = self._get(cid)
            self.assertEqual(row.credit_code, "91130tax0002")
            self.assertEqual(row.tax_no, "91130TAX0002")

    def test_personal_tax_fields_are_ignored(self):
        with self.app.app_context():
            cid = self._create("个人", type="个人",
                               credit_code="91130personal0001",
                               tax_no="PERSONAL-TAX")
            row = self._get(cid)
            self.assertFalse(row.credit_code)
            self.assertFalse(row.tax_no)

            svc.update_customer(row, {
                "name": row.name,
                "type": "个人",
                "credit_code": "91130personal0002",
                "tax_no": "NEW-PERSONAL-TAX",
                "dept_id": self.dept_id,
            }, self.actor)
            db.session.expire_all()
            row = self._get(cid)
            self.assertFalse(row.credit_code)
            self.assertFalse(row.tax_no)

    def test_government_keeps_existing_tax_no(self):
        with self.app.app_context():
            cid = self._create("事业", type="政府/事业单位",
                               tax_no=" gov-tax-001 ")
            row = self._get(cid)
            self.assertEqual(row.tax_no, "GOV-TAX-001")

    def test_contact_wechat_and_other_contact(self):
        with self.app.app_context():
            cid = self._create(
                "联系人", type="企业", contact_name="主联系人",
                contact_phone="13800000000", contact_wechat=" wechat-a ",
                contact_other="QQ 12345",
            )
            row = self._get(cid)
            primary = row.contacts[0]
            self.assertEqual(primary.wechat, "wechat-a")
            self.assertEqual(primary.other_contact, "QQ 12345")

            svc.add_contact(row, {
                "name": "第二联系人", "wechat": "wechat-b",
                "other_contact": "备用 13900000000",
            }, self.actor)
            added = [c for c in self._get(cid).contacts if c.name == "第二联系人"]
            self.assertEqual(len(added), 1)
            self.assertEqual(added[0].wechat, "wechat-b")
            self.assertEqual(added[0].other_contact, "备用 13900000000")

    def test_form_and_detail_follow_customer_type(self):
        with self.app.app_context():
            personal_id = self._create("表单个人", type="个人", tax_no="HIDDEN-TAX")
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(self.actor.id)
            sess["_fresh"] = True

        resp = self.client.get("/customers/new")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn('id="creditCodeField"', body)
        self.assertIn('id="taxNoField"', body)
        self.assertIn("tax.readOnly = enterprise", body)
        self.assertIn("个人客户不登记统一社会信用代码/纳税人识别号", body)

        resp = self.client.get(f"/customers/{personal_id}")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertNotIn("HIDDEN-TAX", body)
        self.assertIn("个人客户不登记统一社会信用代码/税号", body)


if __name__ == "__main__":
    unittest.main(verbosity=2)
