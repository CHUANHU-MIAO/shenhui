"""金额精度（utils.money + models.Money）单元测试。

红线：不算错账。金额必须走 Decimal 精确到分，
任何把金额退回 float 的改动都应该被这组用例挡住。
"""
import sys
import unittest
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "shenhui_app"))
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env

from _env import setup_env  # noqa: E402

# D25：原来这行藏在 TestMoneyColumn.setUpClass 里且用的是 setdefault，
# 外层 shell 一旦有 SHENHUI_DATA_DIR/SHENHUI_DATABASE_URL 就会跑错库。
setup_env("runtime_money_test")

from utils import money  # noqa: E402


class TestMoneyParse(unittest.TestCase):

    def test_rounds_half_up_to_cent(self):
        self.assertEqual(money.to_decimal("2.345"), Decimal("2.35"))
        self.assertEqual(money.to_decimal("2.344"), Decimal("2.34"))
        self.assertEqual(money.to_decimal(Decimal("0.005")), Decimal("0.01"))

    def test_strips_currency_and_thousand_separator(self):
        self.assertEqual(money.to_decimal("¥1,234.56"), Decimal("1234.56"))
        self.assertEqual(money.to_decimal(" ￥ 88 元 "), Decimal("88.00"))

    def test_blank_and_garbage_become_zero(self):
        for value in (None, "", "  ", "abc", "-", ".", float("nan")):
            self.assertEqual(money.to_decimal(value), Decimal("0.00"))

    def test_float_tail_does_not_leak(self):
        self.assertEqual(money.to_decimal(0.1 + 0.2), Decimal("0.30"))
        # float 入参本身已带误差（1.005 实际存 1.00499…），归一到分即可，
        # 这也是为什么表单/CSV/AI 一律先转字符串再转 Decimal。
        self.assertEqual(money.to_decimal(1.005), Decimal("1.00"))
        self.assertEqual(money.to_decimal("1.005"), Decimal("1.01"))

    def test_is_valid(self):
        self.assertTrue(money.is_valid("100"))
        self.assertTrue(money.is_valid(0))
        self.assertFalse(money.is_valid(""))
        self.assertFalse(money.is_valid("一万"))

    def test_sum_of_ignores_none(self):
        self.assertEqual(money.sum_of([]), Decimal("0.00"))
        self.assertEqual(
            money.sum_of([Decimal("0.10"), None, "0.20"]), Decimal("0.30"))

    def test_to_text_and_float(self):
        self.assertEqual(money.to_text("1234.5"), "1234.50")
        self.assertEqual(money.to_float("1234.5"), 1234.5)


class TestReceivablePrecision(unittest.TestCase):

    def test_balance_has_no_float_drift(self):
        from domain import receivable as rules
        payments = [(Decimal("333.33"), "有效")] * 3
        self.assertEqual(
            rules.receivable_balance(Decimal("1000.10"), payments),
            Decimal("0.11"))
        # 同一笔账用 float 算会得到 0.11000000000001364
        self.assertNotEqual(1000.10 - 333.33 * 3, 0.11)

    def test_voided_payment_not_counted(self):
        from domain import receivable as rules
        payments = [(Decimal("500.00"), "作废"), (Decimal("200.00"), "有效")]
        self.assertEqual(
            rules.receivable_balance(Decimal("1000.00"), payments), Decimal("800.00"))

    def test_aging_summary_is_decimal(self):
        from datetime import date, timedelta
        from domain import receivable as rules
        due = date.today() - timedelta(days=10)
        summary = rules.aging_summary([(1, Decimal("100.00"), due)], {})
        self.assertEqual(summary["1-30天"], Decimal("100.00"))
        self.assertEqual(summary["31-60天"], Decimal("0.00"))


class TestMoneyColumn(unittest.TestCase):
    """数据库列：写入/读回都是 Decimal，且精确到分。"""

    @classmethod
    def setUpClass(cls):
        from app import create_app, init_db
        from extensions import db
        from models import User
        cls.app = create_app()
        with cls.app.app_context():
            init_db()
            from models import Contract
            Contract.query.filter_by(contract_no="HT-MONEY-UT").delete()
            db.session.commit()
            cls.uid = User.query.filter_by(username="admin").first().id

    def test_roundtrip_keeps_two_decimals(self):
        from extensions import db
        from models import Contract
        with self.app.app_context():
            con = Contract(
                contract_no="HT-MONEY-UT", name="金额列精度",
                type="销售合同", amount=Decimal("1234.56"),
                status="active", owner_id=self.uid,
            )
            db.session.add(con)
            db.session.commit()
            got = Contract.query.filter_by(contract_no="HT-MONEY-UT").one()
            self.assertIsInstance(got.amount, Decimal)
            self.assertEqual(got.amount, Decimal("1234.56"))
            # 老数据（float 写入）读回也要量化到分
            got.amount = 0.1 + 0.2
            db.session.commit()
            self.assertEqual(
                Contract.query.filter_by(contract_no="HT-MONEY-UT").one().amount,
                Decimal("0.30"))
            db.session.delete(got)
            db.session.commit()


if __name__ == "__main__":
    unittest.main()
