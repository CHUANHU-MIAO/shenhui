"""时效域规则单测：提醒窗口、到期分级、编号、申报说明归类。"""
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "shenhui_app"))

from domain import expiry as rules  # noqa: E402


class TestExpiryRules(unittest.TestCase):

    def test_window_for(self):
        self.assertIsNone(rules.window_for(None))
        self.assertEqual(rules.window_for(-1), "已过期")
        self.assertEqual(rules.window_for(0), "T-3")
        self.assertEqual(rules.window_for(3), "T-3")
        self.assertEqual(rules.window_for(4), "T-10")
        self.assertEqual(rules.window_for(10), "T-10")
        self.assertIsNone(rules.window_for(11))
        self.assertEqual(rules.window_for(2, w1=5, w2=2), "T-3")

    def test_level_for(self):
        today = date(2026, 11, 30)
        self.assertEqual(rules.level_for(None, "有效", today), "longterm")
        self.assertEqual(rules.level_for(today, "已作废", today), "void")
        self.assertEqual(rules.level_for(today - timedelta(days=1), "有效", today), "expired")
        self.assertEqual(rules.level_for(today + timedelta(days=2), "有效", today), "urgent")
        self.assertEqual(rules.level_for(today + timedelta(days=5), "有效", today), "warn")
        self.assertEqual(rules.level_for(today + timedelta(days=20), "有效", today), "near")
        self.assertEqual(rules.level_for(today + timedelta(days=100), "有效", today), "normal")

    def test_next_item_no(self):
        self.assertEqual(rules.next_item_no([]), "T-0001")
        self.assertEqual(rules.next_item_no(["T-0001", "T-0009"]), "T-0010")
        self.assertEqual(rules.next_item_no(["T-0001", "X-0099"]), "T-0002")

    def test_is_declare_note(self):
        self.assertTrue(rules.is_declare_note("换证说明.pdf"))
        self.assertTrue(rules.is_declare_note("2026申报材料.docx"))
        self.assertFalse(rules.is_declare_note("营业执照.jpg"))
        self.assertFalse(rules.is_declare_note(None))

    def test_ai_apply_ready(self):
        class Att:
            def __init__(self, name):
                self.original_name = name

        class Item:
            apply_note = ""

        item = Item()
        self.assertFalse(rules.ai_apply_ready(item, [Att("营业执照.jpg")]))
        self.assertTrue(rules.ai_apply_ready(item, [Att("营业执照.jpg"), Att("申报说明.pdf")]))
        item.apply_note = "换证原因说明"
        self.assertTrue(rules.ai_apply_ready(item, [Att("营业执照.jpg")]))


if __name__ == "__main__":
    unittest.main()
