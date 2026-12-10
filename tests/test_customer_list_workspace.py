"""D7：客户列表工作台（范围、阶段、保存视图、批量条、地区选择器）。"""
import json
import re
import sys
import unittest
from io import BytesIO
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_d7_list")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from config import SUPER_ADMIN  # noqa: E402
from extensions import db  # noqa: E402
from models import (Customer, CustomerCoOwner, CustomerSavedView,  # noqa: E402
                    Dept, Permission, Role, User)


class CustomerListWorkspaceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        with cls.app.app_context():
            init_db()
            cls._seed()

    @classmethod
    def _seed(cls):
        customers = Customer.query.filter(Customer.customer_no.like("D7-%")).all()
        if customers:
            CustomerCoOwner.query.filter(
                CustomerCoOwner.customer_id.in_([row.id for row in customers])
            ).delete(synchronize_session=False)
            Customer.query.filter(Customer.customer_no.like("D7-%")).delete(
                synchronize_session=False)
            db.session.commit()

        roles = {}
        for name in ("员工", "部门经理", "总经理", SUPER_ADMIN):
            role = Role.query.filter_by(name=name).first()
            if role is None:
                role = Role(name=name)
                db.session.add(role)
                db.session.flush()
            roles[name] = role

        depts = {}
        for index, name in enumerate(("D7销售甲部", "D7销售乙部"), 1):
            dept = Dept.query.filter_by(name=name).first()
            if dept is None:
                dept = Dept(name=name, dept_type="sales", sort=710 + index)
                db.session.add(dept)
                db.session.flush()
            depts[name] = dept
            for action in ("view", "edit"):
                exists = Permission.query.filter_by(
                    dept_id=dept.id, module="customer", action=action).first()
                if exists is None:
                    db.session.add(Permission(
                        dept_id=dept.id, module="customer", action=action,
                        allowed=True))
        db.session.commit()

        def make_user(username, real_name, role_name, dept_name):
            user = User.query.filter_by(username=username).first()
            if user is None:
                user = User(username=username, password_hash="x")
                db.session.add(user)
            user.real_name = real_name
            user.role_id = roles[role_name].id
            user.dept_id = depts[dept_name].id
            user.status = "启用"
            user.must_change_password = False
            db.session.commit()
            return user

        cls.staff_a = make_user("d7_staff_a", "D7甲部员工", "员工", "D7销售甲部")
        cls.staff_b = make_user("d7_staff_b", "D7甲部同组", "员工", "D7销售甲部")
        cls.staff_out = make_user("d7_staff_out", "D7乙部员工", "员工", "D7销售乙部")
        cls.manager = make_user(
            "d7_manager", "D7甲部经理", "部门经理", "D7销售甲部")
        cls.gm = make_user("d7_gm", "D7总经理", "总经理", "D7销售甲部")
        cls.super_user = make_user(
            "d7_super", "D7超管", SUPER_ADMIN, "D7销售甲部")

        def make_customer(no, name, owner, dept_name, stage, region_code,
                          region, ctype="企业"):
            row = Customer(
                customer_no=no,
                name=name,
                std_name=name,
                owner_id=owner.id,
                dept_id=depts[dept_name].id,
                pool_status="private",
                stage=stage,
                region_code=region_code,
                region=region,
                type=ctype,
            )
            db.session.add(row)
            db.session.flush()
            return row

        cls.my_intent = make_customer(
            "D7-001", "D7甲重点意向", cls.staff_a, "D7销售甲部",
            "意向", "110000", "北京市")
        cls.my_lead = make_customer(
            "D7-002", "D7甲重点线索", cls.staff_a, "D7销售甲部",
            "线索", "310000", "上海市")
        cls.co_deal = make_customer(
            "D7-003", "D7协办成交", cls.staff_b, "D7销售甲部",
            "成交", "440300", "深圳市")
        cls.dept_intent = make_customer(
            "D7-004", "D7同部门意向", cls.staff_b, "D7销售甲部",
            "意向", "110000", "北京市")
        cls.other_dept = make_customer(
            "D7-005", "D7乙部意向", cls.staff_out, "D7销售乙部",
            "意向", "110000", "北京市")
        db.session.add(CustomerCoOwner(
            customer_id=cls.co_deal.id,
            user_id=cls.staff_a.id,
            status="active",
            added_by=cls.manager.id,
        ))
        db.session.commit()

        cls.ids = {
            "staff": cls.staff_a.id,
            "staff_b": cls.staff_b.id,
            "manager": cls.manager.id,
            "gm": cls.gm.id,
            "super": cls.super_user.id,
        }
        cls.cids = {
            "intent": cls.my_intent.id,
            "lead": cls.my_lead.id,
            "co": cls.co_deal.id,
            "dept": cls.dept_intent.id,
            "other": cls.other_dept.id,
        }

    def _client(self, user_id):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(user_id)
            sess["_fresh"] = True
        return client

    def _body(self, user_id, **params):
        response = self._client(user_id).get("/customers", query_string=params)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def test_01_scope_permissions_and_fallback(self):
        staff_body = self._body(self.ids["staff"], scope="dept")
        self.assertIn("D7甲重点意向", staff_body)
        self.assertIn("D7甲重点线索", staff_body)
        self.assertNotIn(">D7同部门意向</a>", staff_body)
        self.assertNotIn(">D7乙部意向</a>", staff_body)
        self.assertNotIn('data-scope="dept"', staff_body)
        self.assertIn('data-scope="my"', staff_body)

        staff_all = self._body(self.ids["staff"], scope="all")
        self.assertNotIn(">D7同部门意向</a>", staff_all)
        self.assertNotIn('data-scope="all"', staff_all)

        manager_all = self._body(self.ids["manager"], scope="all")
        self.assertIn(">D7同部门意向</a>", manager_all)
        self.assertIn(">D7协办成交</a>", manager_all)
        self.assertNotIn(">D7乙部意向</a>", manager_all)
        self.assertIn('class="cl-scope-tab is-active"', manager_all)
        self.assertNotIn('data-scope="all"', manager_all)
        self.assertIn("?scope=dept", manager_all)

        gm_all = self._body(self.ids["gm"], scope="all")
        self.assertIn(">D7乙部意向</a>", gm_all)
        self.assertIn('data-scope="all"', gm_all)

    def test_02_stage_counts_use_scope_and_other_filters(self):
        body = self._body(
            self.ids["staff"], scope="my", q="重点", region_code="110000")
        self.assertIn('data-stage-count="all">1</b>', body)
        self.assertIn('data-stage-count="意向">1</b>', body)
        self.assertIn('data-stage-count="线索">0</b>', body)
        self.assertIn(">D7甲重点意向</a>", body)
        self.assertNotIn(">D7甲重点线索</a>", body)

        selected = self._body(
            self.ids["staff"], scope="my", q="重点", stage="意向")
        self.assertIn('data-stage-count="意向">1</b>', selected)
        self.assertIn('data-stage-count="线索">1</b>', selected)
        self.assertIn('data-stage="意向"', selected)

    def test_03_saved_views_apply_overwrite_isolate_and_delete(self):
        client = self._client(self.ids["staff"])
        with self.app.app_context():
            CustomerSavedView.query.filter_by(
                user_id=self.ids["staff"]).delete()
            db.session.commit()
        payload = {
            "name": "重点关注",
            "scope": "my",
            "q": "重点",
            "type": "企业",
            "stage": "意向",
            "region": "北京市",
            "region_code": "110000",
        }
        response = client.post("/customers/saved-views", data=payload)
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            rows = CustomerSavedView.query.filter_by(
                user_id=self.ids["staff"]).all()
            self.assertEqual(len(rows), 1)
            self.assertEqual(json.loads(rows[0].params)["stage"], "意向")

        body = client.get("/customers", query_string=payload).get_data(as_text=True)
        self.assertIn("重点关注", body)
        self.assertIn("/customers/saved-views/delete", body)
        self.assertIn('name="csrf_token"', body)
        self.assertIn('name="region"', body)
        self.assertIn('value="北京市"', body)

        payload["q"] = "线索"
        client.post("/customers/saved-views", data=payload)
        with self.app.app_context():
            rows = CustomerSavedView.query.filter_by(
                user_id=self.ids["staff"]).all()
            self.assertEqual(len(rows), 1, "同名视图应覆盖而不是新增")
            self.assertEqual(json.loads(rows[0].params)["q"], "线索")

        manager_body = self._client(self.ids["manager"]).get("/customers").get_data(
            as_text=True)
        self.assertNotIn("重点关注", manager_body, "保存视图必须按当前用户隔离")

        response = client.post("/customers/saved-views/delete", data={
            "name": "重点关注", "scope": "my",
        })
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            self.assertEqual(
                CustomerSavedView.query.filter_by(
                    user_id=self.ids["staff"]).count(), 0)

    def test_04_bulk_bar_and_selected_export_ids(self):
        body = self._body(self.ids["staff"], scope="coowner")
        self.assertIn("data-bulk-bar hidden", body)
        self.assertIn("data-customer-select", body)
        self.assertIn("导出选中", body)
        self.assertIn("批量移交", body)
        self.assertIn('data-batch-transfer-url="/crm/transfer/batch"', body)

        script = (ROOT / "shenhui_app/static/js/customer_list.js").read_text(
            encoding="utf-8")
        self.assertIn("'/customers/export?ids='", script)
        self.assertIn("base + '?ids='", script)
        self.assertIn("全选", body)

        from openpyxl import load_workbook
        export = self._client(self.ids["staff"]).get(
            "/customers/export",
            query_string={
                "ids": f"{self.cids['intent']},{self.cids['co']},"
                       f"{self.cids['other']}",
            },
        )
        self.assertEqual(export.status_code, 200)
        sheet = load_workbook(BytesIO(export.data)).active
        headers = [cell.value for cell in sheet[1]]
        name_index = headers.index("客户名称")
        names = {row[name_index].value for row in sheet.iter_rows(min_row=2)}
        self.assertEqual(names, {"D7甲重点意向", "D7协办成交"})
        self.assertNotIn("D7乙部意向", names, "ids 不能绕过导出数据范围")

    def test_05_region_picker_is_mounted_and_code_stays_exact(self):
        body = self._body(self.ids["staff"], region_code="110000")
        self.assertRegex(
            body,
            re.compile(
                r'<input name="region".*?data-region-picker.*?>', re.S),
        )
        self.assertIn('name="region_code"', body)
        self.assertIn('value="110000"', body)
        self.assertIn("/static/css/customer_list.css", body)
        self.assertIn("/static/js/customer_list.js", body)
        self.assertIn("/static/js/region-picker.js", body)
        self.assertIn(">D7甲重点意向</a>", body)
        self.assertNotIn(">D7甲重点线索</a>", body)

    def test_06_saved_views_are_capped_at_twenty(self):
        client = self._client(self.ids["staff"])
        with self.app.app_context():
            CustomerSavedView.query.filter_by(
                user_id=self.ids["staff"]).delete()
            db.session.commit()
        for index in range(20):
            response = client.post("/customers/saved-views", data={
                "name": f"视图{index}",
                "scope": "my",
            })
            self.assertEqual(response.status_code, 302)
        client.post("/customers/saved-views", data={
            "name": "第二十一条",
            "scope": "my",
        })
        with self.app.app_context():
            rows = CustomerSavedView.query.filter_by(
                user_id=self.ids["staff"]).all()
            self.assertEqual(len(rows), 20)
            self.assertNotIn("第二十一条", [row.name for row in rows])


if __name__ == "__main__":
    unittest.main()
