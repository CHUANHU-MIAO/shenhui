"""P2-05 / P2-06 员工档案：检索、导入导出、工号联动。

覆盖四项验收底线：
1. 搜索按工号/姓名/岗位/部门/电话服务端过滤，且能叠加状态；
2. 导入预览逐行校验，错误明细写明「第 N 行为什么失败」，预览不写库；
3. 导出按字段白名单与筛选导出，并写 ExportLog（含字段范围与行数）；
4. 员工档案以工号联动账号基本信息；重复工号全部同步、空工号不联动。
"""
import io
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_p2_employee_test")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from openpyxl import Workbook, load_workbook  # noqa: E402

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import (  # noqa: E402
    Dept, Employee, ExportLog, OpLog, Role, User, USER_STATUS_ACTIVE,
)
from services import people_ops_service as svc  # noqa: E402

NO_PRE = "P2E-"


def _xlsx(rows):
    wb = Workbook()
    ws = wb.active
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


class P2EmployeeTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        with cls.app.app_context():
            init_db()
            admin = User.query.filter_by(username="admin").first()
            admin.must_change_password = False
            db.session.commit()
            cls.admin_id = admin.id

            role = Role.query.filter_by(name="员工").first() or Role.query.first()
            dept = Dept.query.filter_by(status="启用").first()
            if dept is None:
                dept = Dept(name="P2E测试部", status="启用", sort=90)
                db.session.add(dept)
                db.session.commit()
            cls.dept_id = dept.id
            cls.role_id = role.id
            cls._wipe()

    @classmethod
    def _wipe(cls):
        Employee.query.filter(Employee.employee_no.like(NO_PRE + "%")).delete(
            synchronize_session=False)
        User.query.filter(User.employee_no.like(NO_PRE + "%")).delete(
            synchronize_session=False)
        User.query.filter(User.username.like(NO_PRE + "%")).delete(
            synchronize_session=False)
        Employee.query.filter(Employee.name.like("P2E测试%")).delete(
            synchronize_session=False)
        db.session.commit()

    def setUp(self):
        with self.app.app_context():
            self._wipe()
        self.client = self.app.test_client()
        with self.client.session_transaction() as sess:
            sess["_user_id"] = str(self.admin_id)
            sess["_fresh"] = True

    # ------------------------------------------------------------------ 夹具

    def _add_employee(self, no, name, position="", phone="", dept_id=None,
                      email=None):
        with self.app.app_context():
            emp = Employee(
                employee_no=no, name=name, position=position, phone=phone,
                dept_id=dept_id, email=email, status="在职")
            db.session.add(emp)
            db.session.commit()
            return emp.id

    # ---------------------------------------------------------------- 搜索过滤

    def test_01_search_by_fields(self):
        with self.app.app_context():
            self._add_employee(NO_PRE + "001", "P2E测试张三", "销售经理", "13800000001", self.dept_id)
            self._add_employee(NO_PRE + "002", "P2E测试李四", "会计", "13900000002")
            self._add_employee(NO_PRE + "003", "P2E测试王五", "销售经理", "13700000003")

            by_no = svc.filter_employees({"employee_no": NO_PRE + "001"}).all()
            self.assertEqual([e.name for e in by_no], ["P2E测试张三"])

            by_pos = svc.filter_employees({"position": "销售经理"}).all()
            self.assertEqual({e.name for e in by_pos},
                             {"P2E测试张三", "P2E测试王五"})

            by_phone = svc.filter_employees({"phone": "13900000002"}).all()
            self.assertEqual([e.name for e in by_phone], ["P2E测试李四"])

            by_name = svc.filter_employees({"name": "王五"}).all()
            self.assertEqual([e.name for e in by_name], ["P2E测试王五"])

            by_dept = svc.filter_employees({"dept_id": str(self.dept_id)}).all()
            self.assertIn("P2E测试张三", [e.name for e in by_dept])

            bad_dept = svc.filter_employees({"dept_id": "abc"}).all()
            self.assertEqual(bad_dept, [])

    def test_02_search_page_renders_and_paginates(self):
        with self.app.app_context():
            for i in range(3):
                self._add_employee(f"{NO_PRE}S{i:03d}", f"P2E测试分页{i}",
                                   "岗位X", "13600000000")
        resp = self.client.get("/employees", query_string={"name": "分页", "per_page": 2})
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn("P2E测试分页0", body)
        # 第 3 行在下一页
        self.assertIn("下一页", body)

    # ------------------------------------------------------------------ 导入

    def test_03_import_preview_error_details(self):
        with self.app.app_context():
            self._add_employee(NO_PRE + "100", "P2E测试已存在", "岗位")
        rows = [
            ["工号", "姓名", "岗位", "部门", "状态", "入职日"],
            [NO_PRE + "101", "P2E测试可导入", "销售", "", "在职", "2026-01-01"],
            [NO_PRE + "100", "P2E测试重复工号", "销售", "", "在职", ""],
            ["", "", "销售", "", "在职", ""],
            [NO_PRE + "102", "P2E测试坏日期", "销售", "", "在职", "不是日期"],
        ]
        with self.app.app_context():
            preview = svc.build_preview(_xlsx(rows).getvalue(), "employees.xlsx")
        self.assertEqual(preview["ok"], 1)
        self.assertEqual(preview["bad"], 3)
        detail = " ".join(
            "；".join(it["errors"]) for it in preview["items"] if it["errors"])
        self.assertIn(f"工号 {NO_PRE}100 已存在", detail)
        self.assertIn("姓名为空", detail)
        self.assertIn("格式无法识别", detail)

    def test_04_import_preview_does_not_write(self):
        rows = [["工号", "姓名"], [NO_PRE + "200", "P2E测试预览不落库"]]
        with self.app.app_context():
            preview = svc.build_preview(_xlsx(rows).getvalue(), "employees.xlsx")
            self.assertIsNone(Employee.query.filter_by(
                name="P2E测试预览不落库").first())
        self.assertEqual(preview["ok"], 1)

    def test_05_import_commit_writes_valid_rows(self):
        rows = [
            ["工号", "姓名", "岗位", "状态"],
            [NO_PRE + "300", "P2E测试提交甲", "销售", "在职"],
            [NO_PRE + "301", "P2E测试提交乙", "技术", "在职"],
        ]
        with self.app.app_context():
            preview = svc.build_preview(_xlsx(rows).getvalue(), "employees.xlsx")
            ok, skipped, errors = svc.commit_preview(preview, "导入员")
            self.assertEqual((ok, skipped), (2, 0))
            self.assertIsNotNone(Employee.query.filter_by(
                employee_no=NO_PRE + "300").first())
            self.assertIsNotNone(Employee.query.filter_by(
                employee_no=NO_PRE + "301").first())
            self.assertTrue(OpLog.query.filter_by(
                object_type="员工档案", action="导入").first() is not None)

    # ------------------------------------------------------------------ 导出

    def test_06_export_writes_export_log_and_whitelist(self):
        with self.app.app_context():
            self._add_employee(NO_PRE + "400", "P2E测试导出", "销售", "13811112222",
                               self.dept_id, email="p2e@example.com")
            before = ExportLog.query.filter_by(module="employee").count()

        resp = self.client.get("/employees/export",
                               query_string={"name": "P2E测试导出"})
        self.assertEqual(resp.status_code, 200)
        ws = load_workbook(io.BytesIO(resp.data)).active
        headers = [c.value for c in ws[1]]
        # 默认白名单含工号/姓名，不含敏感字段
        self.assertIn("工号", headers)
        self.assertIn("姓名", headers)
        self.assertNotIn("手机", headers)
        self.assertNotIn("身份证号", headers)
        self.assertIn("P2E测试导出", [c.value for c in ws["B"]])

        with self.app.app_context():
            after = ExportLog.query.filter_by(module="employee").count()
            self.assertEqual(after, before + 1)
            log = ExportLog.query.filter_by(module="employee").order_by(
                ExportLog.id.desc()).first()
            self.assertIn("name", log.field_scope.split(","))
            self.assertNotIn("phone", log.field_scope.split(","))
            self.assertIn("P2E测试导出", log.filter_snapshot)
            self.assertGreaterEqual(log.row_count, 1)

    # ---------------------------------------------------------------- 工号联动

    def test_07_link_syncs_user_basic_fields(self):
        with self.app.app_context():
            user = User(
                username=NO_PRE + "u500", real_name="旧姓名",
                dept_id=self.dept_id, role_id=self.role_id,
                password_hash="x", status=USER_STATUS_ACTIVE,
                must_change_password=False, employee_no=NO_PRE + "500")
            db.session.add(user)
            db.session.commit()
            uid = user.id

            emp = Employee(employee_no=NO_PRE + "500", name="新姓名",
                           dept_id=self.dept_id, email="new@example.com",
                           status="在职")
            db.session.add(emp)
            db.session.commit()
            eid = emp.id

            data = {
                "employee_no": NO_PRE + "500", "name": "新姓名",
                "gender": "", "phone": "", "email": "new@example.com",
                "id_no": "", "position": "经理", "dept_id": self.dept_id,
                "status": "在职", "handover_to": "", "handover_status": "",
                "handover_note": "", "remark": "",
                "entry_date": None, "leave_date": None,
            }
            svc.save_employee(data, "编辑员", employee=db.session.get(Employee, eid))
            refreshed = db.session.get(User, uid)
            self.assertEqual(refreshed.real_name, "新姓名")
            self.assertEqual(refreshed.email, "new@example.com")
            self.assertEqual(refreshed.dept_id, self.dept_id)
            self.assertTrue(OpLog.query.filter_by(
                object_type="账号", action="工号联动").first() is not None)

    def test_08_link_duplicate_and_empty_no(self):
        with self.app.app_context():
            # 重复工号：两个账号都同步
            users = []
            for i in range(2):
                u = User(username=f"{NO_PRE}du{i}", real_name="旧名",
                         dept_id=self.dept_id, role_id=self.role_id,
                         password_hash="x", status=USER_STATUS_ACTIVE,
                         must_change_password=False, employee_no=NO_PRE + "600")
                db.session.add(u)
                users.append(u)
            db.session.commit()
            uids = [u.id for u in users]
            emp = Employee(employee_no=NO_PRE + "600", name="同步名",
                           dept_id=self.dept_id, status="在职")
            db.session.add(emp)
            db.session.commit()
            changed = svc.sync_user_from_employee(emp, "联动员")
            self.assertIn("real_name", changed)
            for uid in uids:
                self.assertEqual(db.session.get(User, uid).real_name, "同步名")

            # 空工号不联动，返回空
            emp_no = Employee(employee_no=NO_PRE + "601", name="空工号测试",
                              dept_id=self.dept_id, status="在职")
            emp_no.employee_no = ""
            self.assertEqual(svc.sync_user_from_employee(emp_no, "联动员"), [])

    def test_081_link_matches_issued_username(self):
        """发放账号流程只把工号写进 username，也要能被联动命中。"""
        with self.app.app_context():
            u = User(username=NO_PRE + "650", real_name="发放旧名",
                     dept_id=self.dept_id, role_id=self.role_id,
                     password_hash="x", status=USER_STATUS_ACTIVE,
                     must_change_password=False, employee_no=None)
            db.session.add(u)
            db.session.commit()
            uid = u.id
            emp = Employee(employee_no=NO_PRE + "650", name="联动新名",
                           dept_id=self.dept_id, status="在职")
            db.session.add(emp)
            db.session.commit()
            svc.sync_user_from_employee(emp, "联动员")
            self.assertEqual(db.session.get(User, uid).real_name, "联动新名")

    def test_09_standalone_account_creation_unaffected(self):
        """账号侧可无工号独立建号，联动不应破坏（不改 admin.py）。"""
        with self.app.app_context():
            u = User(username=NO_PRE + "standalone", real_name="独立账号",
                     dept_id=self.dept_id, role_id=self.role_id,
                     password_hash="x", status=USER_STATUS_ACTIVE,
                     must_change_password=False, employee_no=None)
            db.session.add(u)
            db.session.commit()
            self.assertIsNotNone(User.query.filter_by(
                username=NO_PRE + "standalone").first())

    def test_10_template_headers(self):
        resp = self.client.get("/employees/import/template")
        self.assertEqual(resp.status_code, 200)
        ws = load_workbook(io.BytesIO(resp.data)).active
        headers = [c.value for c in ws[1]]
        self.assertIn("工号", headers)
        self.assertIn("姓名", headers)
        self.assertIn("部门", headers)


if __name__ == "__main__":
    unittest.main()
