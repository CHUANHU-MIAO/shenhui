"""应收账龄域规则单测（阶段 8 / M1）：纯 Python，金额与账龄计算可审计。"""
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "shenhui_app"))

from domain import receivable as rules  # noqa: E402


class TestReceivableRules(unittest.TestCase):

    def test_balance_no_payments(self):
        self.assertEqual(rules.receivable_balance(100000, []), 100000)

    def test_balance_deducts_only_valid(self):
        payments = [(30000, "有效"), (10000, "已作废"), (20000, "有效")]
        self.assertEqual(rules.receivable_balance(100000, payments), 50000)

    def test_balance_never_negative_by_rounding(self):
        self.assertEqual(rules.receivable_balance(100.05, [(100.05, "有效")]), 0.0)

    def test_aging_days(self):
        today = date(2026, 11, 30)
        self.assertEqual(rules.aging_days(today - timedelta(days=45), today), 45)
        self.assertEqual(rules.aging_days(today + timedelta(days=10), today), -10)
        self.assertIsNone(rules.aging_days(None, today))

    def test_aging_bucket(self):
        self.assertEqual(rules.aging_bucket(-5), "未逾期")
        self.assertEqual(rules.aging_bucket(0), "1-30天")   # 到期当天起算逾期
        self.assertEqual(rules.aging_bucket(15), "1-30天")
        self.assertEqual(rules.aging_bucket(45), "31-60天")
        self.assertEqual(rules.aging_bucket(80), "61-90天")
        self.assertEqual(rules.aging_bucket(120), "91-180天")
        self.assertEqual(rules.aging_bucket(200), "180天以上")
        self.assertEqual(rules.aging_bucket(None), "无到期日")

    def test_aging_summary_excludes_paid(self):
        today = date(2026, 11, 30)
        contracts = [
            (1, 10000, today - timedelta(days=10)),
            (2, 20000, today - timedelta(days=40)),
            (3, 5000, today - timedelta(days=400)),
            (4, 8000, today - timedelta(days=5)),
        ]
        payments = {
            1: [(10000, "有效")],  # 已收回，不计入
            2: [(5000, "有效")],   # 余 15000
            3: [(0, "有效")],      # 余 5000
            4: [],                 # 余 8000
        }
        summary = rules.aging_summary(contracts, payments, today)
        self.assertEqual(summary["31-60天"], 15000.0)   # 合同2 逾期 40 天
        self.assertEqual(summary["180天以上"], 5000.0)  # 合同3 逾期 400 天
        self.assertEqual(summary["1-30天"], 8000.0)     # 合同4 逾期 5 天
        self.assertEqual(summary["91-180天"], 0.0)

    def test_not_due_contract_goes_to_not_overdue_bucket(self):
        """未到期（负数账龄）必须落到"未逾期"桶，不能 KeyError。"""
        today = date(2026, 11, 30)
        contracts = [(1, 12000, today + timedelta(days=45))]
        summary = rules.aging_summary(contracts, {}, today)
        self.assertEqual(summary["未逾期"], 12000.0)
        self.assertEqual(summary["无到期日"], 0.0)

    def test_ai_suggestion_filters_unknown_fields(self):
        result = rules.ai_suggestion_to_fields(
            {"invoice_no": "FP-001", "amount": "1000", "evil_field": "drop", "remark": ""},
            defaults={"source": "ai"},
        )
        self.assertEqual(result["invoice_no"], "FP-001")
        self.assertEqual(result["source"], "ai")
        self.assertEqual(result["amount"], "1000")
        self.assertNotIn("evil_field", result)
        self.assertNotIn("remark", result)


if __name__ == "__main__":
    unittest.main()
