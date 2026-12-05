"""M1 应收账龄模块端到端验证（阶段 8 验收标准）。

验证四点：
1. 应收余额从明细实时算，不存冗余字段
2. 发票与合同多对多关联
3. 登记收款后余额实时变化
4. 三个页面可正常渲染（不改既有模块核心代码）
"""
import shutil
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_m1_test")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import User, Contract, Customer, Payment, Invoice  # noqa: E402
from services import receivable_service as svc  # noqa: E402


class TestM1EndToEnd(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        # 不删整个目录（Windows 下其他测试的连接会占用 db 文件）；
        # 只清理本测试自己插入的测试数据，保证可重复运行。
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        with cls.app.app_context():
            init_db()
            from models import Payment, Invoice, InvoiceContract
            old = Contract.query.filter_by(contract_no="HT-M1-0001").all()
            old_ids = [c.id for c in old]
            if old_ids:
                Payment.query.filter(Payment.contract_id.in_(old_ids)).delete(synchronize_session=False)
                db.session.commit()
            for inv in Invoice.query.filter(Invoice.invoice_no.in_(["FP-M1-001", "FP-AI-001"])).all():
                db.session.delete(inv)
            db.session.commit()
            for c in old:
                db.session.delete(c)
            db.session.commit()
            Payment.query.filter(Payment.payment_no == "SK-M1-001").delete(synchronize_session=False)
            db.session.commit()
            admin = User.query.filter_by(username="admin").first()
            admin.must_change_password = False
            db.session.commit()
            cls.admin_id = admin.id
            cust = Customer.query.first()
            con = Contract(
                contract_no="HT-M1-0001", name="M1测试合同", amount=100000,
                customer_id=cust.id if cust else None, status="active",
                owner_id=admin.id, dept_id=admin.dept_id,
                end_date=date.today() - timedelta(days=10),
            )
            db.session.add(con)
            db.session.commit()
            cls.contract_id = con.id

    def _client(self):
        c = self.app.test_client()
        with c.session_transaction() as s:
            s["_user_id"] = str(self.admin_id)
            s["_fresh"] = True
        return c

    def test_01_pages_render(self):
        c = self._client()
        for url in ("/receivables", "/receivables/payment/new", "/receivables/invoice/new"):
            r = c.get(url)
            self.assertEqual(r.status_code, 200, f"{url} -> {r.status_code}")

    def test_02_balance_before_payment(self):
        c = self._client()
        r = c.get("/receivables")
        self.assertIn(b"100,000.00", r.data)  # 应收余额 = 全额

    def test_03_record_payment_and_realtime_balance(self):
        with self.app.app_context():
            admin = db.session.get(User, self.admin_id)
            con = db.session.get(Contract, self.contract_id)
            svc.record_payment(
                con, {"amount": "30000", "paid_date": "2026-11-01", "payment_no": "SK-M1-001"},
                admin,
            )
            db.session.commit()
        c = self._client()
        r = c.get("/receivables")
        self.assertIn(b"70,000.00", r.data)  # 100000 - 30000
        self.assertIn(b"30,000.00", r.data)  # 已收款

    def test_04_invoice_many_to_many(self):
        with self.app.app_context():
            admin = db.session.get(User, self.admin_id)
            con = db.session.get(Contract, self.contract_id)
            inv = svc.record_invoice(
                {"invoice_no": "FP-M1-001", "amount": "30000", "title": "M1测试发票"},
                [con.id], admin,
            )
            db.session.commit()
            self.assertEqual(len(inv.contracts), 1)
            self.assertEqual(inv.contracts[0].id, con.id)

    def test_05_invoice_does_not_change_balance(self):
        """开票 ≠ 收款：登记发票后应收余额不变（仍是 70000）。"""
        c = self._client()
        r = c.get("/receivables")
        self.assertIn(b"70,000.00", r.data)

    def test_06_ai_suggestion_no_db_write(self):
        """AI 建议只返回字段字典，不写库。"""
        with self.app.app_context():
            before = Payment.query.count()
            suggestion = svc.apply_ai_suggestion(
                {"invoice_no": "FP-AI-001", "amount": "5000", "evil": "x"}
            )
            self.assertEqual(suggestion["invoice_no"], "FP-AI-001")
            self.assertNotIn("evil", suggestion)
            self.assertEqual(Payment.query.count(), before)


if __name__ == "__main__":
    unittest.main()
