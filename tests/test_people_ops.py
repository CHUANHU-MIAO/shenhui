"""M3 领域规则单测：员工编号、交接与发放账号口径（纯函数）。"""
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

    def test_handover_complete(self):
        self.assertTrue(r.handover_complete("已交接", " 张三 "))
        self.assertFalse(r.handover_complete("已交接", ""))
        self.assertFalse(r.handover_complete("交接中", "张三"))

    def test_leave_summary(self):
        self.assertIsNone(r.leave_summary("在职", None, "未交接", ""))
        self.assertEqual(r.leave_summary("离职", date.today(), "已交接", "李四"), "已离职并完成交接")
        self.assertIn("交接未完成", r.leave_summary("离职", date.today(), "未交接", ""))

    def test_issue_account_defaults(self):
        """发放账号固定普通成员 + 初始密码，不给管理员角色。"""
        self.assertEqual(r.ISSUE_ACCOUNT_ROLE, "普通成员")
        self.assertEqual(r.ISSUE_ACCOUNT_PASSWORD, "123456")

    def test_checklist_present(self):
        self.assertIn("名下客户档案", r.HANDOVER_CHECKLIST)
        self.assertIn("系统账号权限", r.HANDOVER_CHECKLIST)


if __name__ == "__main__":
    unittest.main()
