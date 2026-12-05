"""工作台近 6 月签约额 + 合同台账批量导出。

覆盖：
1. 近 6 个月按月归集，月标签数量固定为 6，当月是最后一格
2. 超过 6 个月的历史合同不计入
3. 归集走 sign_date（签订日），不是录入时间——
   补录历史合同不应算进本月业绩
4. 数据范围生效：别的部门的合同不进本部门员工的小计
5. 批量导出带 ids 时只导出所选；传了范围外的 id 也导不出来
6. 不带 ids 时仍按筛选导出（原有行为不回归）
"""
import io
import sys
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_dash_test")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from flask_login import login_user  # noqa: E402

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import Contract, Dept, Permission, Role, User  # noqa: E402
from services.dashboard_service import _recent_months  # noqa: E402

D1, D2 = "统计测试部甲", "统计测试部乙"
U1 = "DS0001"


def _shift_month(year, month, delta):
    index = year * 12 + (month - 1) + delta
    return index // 12, index % 12 + 1


class DashboardExportTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        today = date.today()
        with cls.app.app_context():
            init_db()
            admin = User.query.filter_by(username="admin").first()
            admin.must_change_password = False

            depts = {}
            for name in (D1, D2):
                dept = Dept.query.filter_by(name=name).first()
                if dept is None:
                    dept = Dept(name=name, sort=97)
                    db.session.add(dept)
                    db.session.commit()
                depts[name] = dept.id

            member_role = Role.query.filter_by(name="员工").first()
            user = User.query.filter_by(username=U1).first()
            if user is None:
                user = User(username=U1, real_name="统计测试员工", dept_id=depts[D1],
                            role_id=member_role.id if member_role else None,
                            password_hash="x", status="启用")
                db.session.add(user)
            user.dept_id = depts[D1]
            user.must_change_password = False
            db.session.commit()

            for action, allowed in (("view", True), ("edit", False)):
                row = Permission.query.filter_by(
                    dept_id=depts[D1], module="contract", action=action
                ).first()
                if row is None:
                    db.session.add(Permission(dept_id=depts[D1], module="contract",
                                              action=action, allowed=allowed))
                else:
                    row.allowed = allowed
            db.session.commit()

            old_y, old_m = _shift_month(today.year, today.month, -8)
            fixtures = [
                # (number, name, dept, amount, sign_date)
                ("HT-DS-0001", "本月合同", depts[D1], Decimal("1000.00"), today),
                ("HT-DS-0002", "八个月前的老合同", depts[D1], Decimal("5000.00"),
                 date(old_y, old_m, 15)),
                ("HT-DS-0003", "乙部门合同", depts[D2], Decimal("900.00"), today),
            ]
            for no, name, dept_id, amount, sign in fixtures:
                if Contract.query.filter_by(contract_no=no).first() is None:
                    db.session.add(Contract(
                        contract_no=no, name=name, type="销售合同", amount=amount,
                        status="active", dept_id=dept_id, sign_date=sign,
                        end_date=today,
                    ))
            db.session.commit()

            cls.ids = {c.contract_no: c.id for c in Contract.query.all()}
            cls.user_id = user.id
            cls.dept1 = depts[D1]

        cls.client = cls.app.test_client()
        with cls.client.session_transaction() as sess:
            sess["_user_id"] = str(cls.user_id)
            sess["_fresh"] = True

    # ------------------------------------------------------------ 近 6 月
    def test_six_buckets_with_current_month_last(self):
        with self.app.test_request_context():
            user = db.session.get(User, self.user_id)
            login_user(user)
            rows = _recent_months(True, date.today())
        self.assertEqual(len(rows), 6)
        today = date.today()
        self.assertEqual(rows[-1]["label"], f"{today.month}月")
        self.assertTrue(rows[-1]["current"])

    def test_current_month_amount(self):
        with self.app.test_request_context():
            login_user(db.session.get(User, self.user_id))
            rows = _recent_months(True, date.today())
        # 本月只算本部门那份 1000，不含乙部门 900
        self.assertEqual(rows[-1]["amount"], Decimal("1000.00"))

    def test_old_contract_excluded(self):
        with self.app.test_request_context():
            login_user(db.session.get(User, self.user_id))
            rows = _recent_months(True, date.today())
        self.assertNotIn(Decimal("5000.00"), [r["amount"] for r in rows])

    def test_module_off_returns_empty(self):
        with self.app.test_request_context():
            login_user(db.session.get(User, self.user_id))
            self.assertEqual(_recent_months(False, date.today()), [])

    # ------------------------------------------------------------ 批量导出
    def _export(self, query):
        resp = self.client.get("/contracts/export", query_string=query)
        self.assertEqual(resp.status_code, 200)
        wb = load_workbook(io.BytesIO(resp.data))
        return wb.active

    def test_export_selected_only(self):
        mine = self.ids["HT-DS-0001"]
        sheet = self._export({"ids": f"{mine}"})
        self.assertEqual(sheet.max_row, 2)              # 表头 + 1 条
        self.assertEqual(sheet.cell(row=2, column=1).value, "HT-DS-0001")

    def test_export_selected_ignores_out_of_scope(self):
        mine = self.ids["HT-DS-0001"]
        other = self.ids["HT-DS-0003"]                  # 乙部门，传了也导不出
        sheet = self._export({"ids": f"{mine},{other}"})
        numbers = [sheet.cell(row=r, column=1).value for r in range(2, sheet.max_row + 1)]
        self.assertEqual(numbers, ["HT-DS-0001"])

    def test_export_without_ids_keeps_filter_behavior(self):
        sheet = self._export({"q": "HT-DS"})
        numbers = [sheet.cell(row=r, column=1).value for r in range(2, sheet.max_row + 1)]
        self.assertIn("HT-DS-0001", numbers)
        self.assertNotIn("HT-DS-0003", numbers, "乙部门合同不应对本部门可见")

    def test_export_with_bad_ids_is_empty_not_error(self):
        sheet = self._export({"ids": "abc,,"})
        self.assertEqual(sheet.max_row, 1)              # 只有表头


if __name__ == "__main__":
    unittest.main()
