"""M3 领域规则单测：员工交接、印章状态与编号（纯函数）。"""
import sys
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "shenhui_app"))

from domain import people_ops as r  # noqa: E402


class PeopleOpsTest(unittest.TestCase):
    def test_numbers(self):
        self.assertEqual(r.next_employee_no(["YG-0001", "YG-0003", "X-9"]), "YG-0004")
        self.assertEqual(r.next_seal_no([]), "YZ-0001")
        self.assertEqual(r.next_use_no(["YY-0002"]), "YY-0003")

    def test_handover_complete(self):
        self.assertTrue(r.handover_complete("已交接", " 张三 "))
        self.assertFalse(r.handover_complete("已交接", ""))
        self.assertFalse(r.handover_complete("交接中", "张三"))

    def test_leave_summary(self):
        self.assertIsNone(r.leave_summary("在职", None, "未交接", ""))
        self.assertEqual(r.leave_summary("离职", date.today(), "已交接", "李四"), "已离职并完成交接")
        self.assertIn("交接未完成", r.leave_summary("离职", date.today(), "未交接", ""))

    def test_seal_status(self):
        self.assertTrue(r.is_seal_available("在库"))
        self.assertFalse(r.is_seal_available("借出"))
        self.assertEqual(r.use_status_for(None), "借出")
        self.assertEqual(r.use_status_for(date.today()), "已归还")
        self.assertEqual(r.use_status_for(None, cancelled=True), "已作废")

    def test_checklist_present(self):
        self.assertIn("名下客户档案", r.HANDOVER_CHECKLIST)
        self.assertIn("系统账号权限", r.HANDOVER_CHECKLIST)


if __name__ == "__main__":
    unittest.main()
