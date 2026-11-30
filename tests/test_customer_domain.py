"""客户领域规则单测：纯 Python，不需要 Flask 应用上下文。

运行：python -m unittest tests.test_customer_domain -v
"""
import sys
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "shenhui_app"))

from domain import customer as rules  # noqa: E402


class FakeContact:
    def __init__(self, cid, primary):
        self.id = cid
        self.is_primary = primary


class FakeFollowup:
    def __init__(self, d):
        self.follow_date = d


class TestCustomerRules(unittest.TestCase):

    def test_normalize_level(self):
        self.assertEqual(rules.normalize_level("a"), "A")
        self.assertEqual(rules.normalize_level("C"), "C")
        self.assertEqual(rules.normalize_level("X"), "B")
        self.assertEqual(rules.normalize_level(None), "B")
        self.assertEqual(rules.normalize_level("", default="A"), "A")

    def test_default_status(self):
        self.assertEqual(rules.default_status(""), "合作中")
        self.assertEqual(rules.default_status("   "), "合作中")
        self.assertEqual(rules.default_status("已终止"), "已终止")

    def test_next_customer_no_empty(self):
        today = date(2026, 11, 30)
        self.assertEqual(rules.next_customer_no([], today), "KH-2026-0001")

    def test_next_customer_no_increments(self):
        today = date(2026, 11, 30)
        existing = ["KH-2026-0001", "KH-2026-0007", "KH-2025-0099", "KH-2026-xxxx"]
        self.assertEqual(rules.next_customer_no(existing, today), "KH-2026-0008")

    def test_new_primary_contact_demotes_old(self):
        contacts = [FakeContact(1, True), FakeContact(2, False)]
        changes = rules.new_primary_contact(contacts, target_id=2)
        self.assertEqual(len(changes), 1)
        self.assertIs(changes[0][0], contacts[0])
        self.assertFalse(changes[0][1])

    def test_new_primary_contact_same_target(self):
        contacts = [FakeContact(1, True), FakeContact(2, False)]
        self.assertEqual(rules.new_primary_contact(contacts, target_id=1), [])

    def test_followup_overdue(self):
        today = date(2026, 11, 30)
        self.assertTrue(rules.followup_overdue(date(2026, 11, 29), today))
        self.assertFalse(rules.followup_overdue(date(2026, 11, 30), today))
        self.assertFalse(rules.followup_overdue(date(2026, 12, 1), today))
        self.assertFalse(rules.followup_overdue(None, today))

    def test_sort_followups(self):
        fs = [
            FakeFollowup(date(2026, 1, 1)),
            FakeFollowup(None),
            FakeFollowup(date(2026, 11, 30)),
        ]
        sorted_fs = rules.sort_followups(fs)
        self.assertEqual(sorted_fs[0].follow_date, date(2026, 11, 30))
        self.assertEqual(sorted_fs[1].follow_date, date(2026, 1, 1))
        self.assertIsNone(sorted_fs[2].follow_date)


if __name__ == "__main__":
    unittest.main()
