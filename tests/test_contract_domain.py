"""合同领域规则单测：状态机、编号、查重、显示状态。纯 Python。"""
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "shenhui_app"))

from domain import contract as rules  # noqa: E402


class FakeContract:
    def __init__(self, no="", name="", party="", amount=0, sign=None):
        self.contract_no = no
        self.name = name
        self.counterparty = party
        self.amount = amount
        self.sign_date = sign


class TestContractRules(unittest.TestCase):

    def test_state_machine(self):
        self.assertTrue(rules.can_transition("pending", "active"))
        self.assertTrue(rules.can_transition("pending", "terminated"))
        self.assertTrue(rules.can_transition("active", "archived"))
        self.assertTrue(rules.can_transition("active", "terminated"))
        self.assertFalse(rules.can_transition("pending", "archived"))
        self.assertFalse(rules.can_transition("archived", "active"))
        self.assertFalse(rules.can_transition("terminated", "pending"))
        self.assertFalse(rules.can_transition("unknown", "active"))

    def test_next_contract_no_2026_base(self):
        today = date(2026, 11, 30)
        self.assertEqual(rules.next_contract_no([], today), "HT-2026-0412")
        self.assertEqual(rules.next_contract_no(["HT-2026-0412", "HT-2026-0500"], today),
                         "HT-2026-0501")

    def test_next_contract_no_other_year(self):
        today = date(2027, 1, 5)
        self.assertEqual(rules.next_contract_no([], today), "HT-2027-0001")
        self.assertEqual(rules.next_contract_no(["HT-2027-0003"], today), "HT-2027-0004")

    def test_duplicate_exact_name_party(self):
        sign = date(2026, 1, 1)
        existing = [FakeContract("HT-X", "测试合同", "甲公司", 1, sign)]
        dupes = rules.is_duplicate_candidate("HT-Y", "测试合同", "甲公司", 999, date(2026, 6, 1), existing)
        self.assertEqual(len(dupes), 1)

    def test_duplicate_no_amount_date(self):
        sign = date(2026, 1, 1)
        existing = [FakeContract("HT-2026-0412-01", "另一合同", "乙公司", 100, sign)]
        dupes = rules.is_duplicate_candidate(
            "HT-2026-0412-02", "不同名字", "不同单位", 100, sign + timedelta(days=3), existing)
        self.assertEqual(len(dupes), 1)

    def test_not_duplicate_when_date_far(self):
        sign = date(2026, 1, 1)
        existing = [FakeContract("HT-2026-0412-01", "另一合同", "乙公司", 100, sign)]
        dupes = rules.is_duplicate_candidate(
            "HT-2026-0412-02", "不同名字", "不同单位", 100, date(2026, 3, 1), existing)
        self.assertEqual(len(dupes), 0)

    def test_display_status(self):
        today = date(2026, 11, 30)
        self.assertEqual(rules.display_status("pending", None, today), "待签署")
        self.assertEqual(rules.display_status("archived", None, today), "已归档")
        self.assertEqual(rules.display_status("terminated", None, today), "已终止")
        self.assertEqual(rules.display_status("active", today - timedelta(days=1), today), "已到期")
        self.assertEqual(rules.display_status("active", today + timedelta(days=7), today), "待续签")
        self.assertEqual(rules.display_status("active", today + timedelta(days=20), today), "临期")
        self.assertEqual(rules.display_status("active", today + timedelta(days=100), today), "履行中")
        self.assertEqual(rules.display_status("active", None, today), "履行中")

    def test_remaining_days(self):
        today = date(2026, 11, 30)
        self.assertEqual(rules.remaining_days(date(2026, 12, 5), today), 5)
        self.assertIsNone(rules.remaining_days(None, today))


if __name__ == "__main__":
    unittest.main()
