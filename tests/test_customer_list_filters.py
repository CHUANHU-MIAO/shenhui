"""TC-P0-03-004：客户列表阶段/部门/地区编码组合筛选。

验收点（V1.3 P0-3「客户列表、筛选、搜索」）：

1. ``stage`` 只接受 ``services.customer_service.CUSTOMER_STAGES`` 内的合法值，
   非法值忽略且不 500；
2. ``dept_id`` 只作为**收窄条件**叠加在 ``visible_customer_query`` 之后：
   经理/员工手工改 URL 也不能看到数据范围外的客户；
3. ``region_code`` 字符串精确匹配，空值忽略；
4. ``q`` / ``type`` / ``stage`` / ``dept_id`` / ``region_code`` 同时生效（AND）；
5. 筛选栏回填 stage / dept_id / region_code，部门下拉只列用户可见范围内的部门。
"""
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_d5_filter")
# 与线上一致地打开 CRM 分级可见（必须在 setup_env 之后设，避免被它清掉）
os.environ["SHENHUI_CRM_ENABLED"] = "1"
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from config import SUPER_ADMIN  # noqa: E402
from extensions import db  # noqa: E402
from models import Customer, Dept, Permission, Role, User  # noqa: E402


class CustomerListFiltersTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        with cls.app.app_context():
            init_db()

            roles = {}
            for name in ("员工", "部门经理", "总经理", SUPER_ADMIN):
                role = Role.query.filter_by(name=name).first()
                if role is None:
                    role = Role(name=name)
                    db.session.add(role)
                    db.session.flush()
                roles[name] = role

            depts = {}
            for idx, name in enumerate(("D5甲部", "D5乙部", "D5丙部"), 1):
                dept = Dept.query.filter_by(name=name).first()
                if dept is None:
                    dept = Dept(name=name, dept_type="sales", sort=520 + idx)
                    db.session.add(dept)
                    db.session.flush()
                depts[name] = dept
                for action in ("view", "edit"):
                    exists = Permission.query.filter_by(
                        dept_id=dept.id, module="customer", action=action).first()
                    if exists is None:
                        db.session.add(Permission(
                            dept_id=dept.id, module="customer",
                            action=action, allowed=True))
            db.session.commit()

            def _user(username, real_name, role_name, dept_name):
                user = User.query.filter_by(username=username).first()
                if user is None:
                    user = User(username=username, password_hash="x")
                    db.session.add(user)
                user.real_name = real_name
                user.dept_id = depts[dept_name].id
                user.role_id = roles[role_name].id
                user.status = "启用"
                user.must_change_password = False
                db.session.commit()
                return user

            cls.staff_a = _user("d5_staff_a", "D5甲部员工", "员工", "D5甲部")
            cls.staff_b = _user("d5_staff_b", "D5乙部员工", "员工", "D5乙部")
            cls.staff_c = _user("d5_staff_c", "D5丙部员工", "员工", "D5丙部")
            cls.manager_a = _user("d5_manager_a", "D5甲部经理", "部门经理", "D5甲部")
            cls.gm = _user("d5_gm", "D5总经理", "总经理", "D5甲部")
            cls.super_user = _user("d5_super", "D5超管", SUPER_ADMIN, "D5甲部")

            # 幂等：只清本夹具前缀的客户，避免污染其它测试数据。
            Customer.query.filter(
                Customer.customer_no.like("D5-%")
            ).delete(synchronize_session=False)
            db.session.commit()

            def _customer(no, name, dept_name, owner, stage, region_code, ctype):
                row = Customer(
                    customer_no=no, name=name, std_name=name,
                    dept_id=depts[dept_name].id, owner_id=owner.id,
                    pool_status="private", stage=stage,
                    region_code=region_code, type=ctype,
                )
                db.session.add(row)
                return row

            # 四条件组合的「只差一项」样本：用于证明 AND 语义。
            cls.c1 = _customer("D5-001", "D5北京意向客户", "D5甲部",
                               cls.staff_a, "意向", "110000", "企业")   # 全中
            cls.c2 = _customer("D5-002", "D5上海成交客户", "D5甲部",
                               cls.staff_a, "成交", "310000", "企业")
            cls.c3 = _customer("D5-003", "D5北京线索客户", "D5乙部",
                               cls.staff_b, "线索", "110000", "企业")
            cls.c4 = _customer("D5-004", "D5深圳意向客户", "D5乙部",
                               cls.staff_b, "意向", "440300", "个人")
            cls.c5 = _customer("D5-005", "D5天津意向客户", "D5甲部",
                               cls.staff_a, "意向", "110000", "企业")   # q 不中
            cls.c6 = _customer("D5-006", "D5北京线索客户甲", "D5甲部",
                               cls.staff_a, "线索", "110000", "企业")   # stage 不中
            cls.c7 = _customer("D5-007", "D5北京意向客户乙", "D5乙部",
                               cls.staff_b, "意向", "110000", "企业")   # dept 不中
            cls.c8 = _customer("D5-008", "D5北京意向客户丙", "D5甲部",
                               cls.staff_a, "意向", "310000", "企业")   # region 不中
            cls.c9 = _customer("D5-009", "D5丙部意向客户", "D5丙部",
                               cls.staff_c, "意向", "110000", "企业")
            db.session.commit()

            cls.dept_a_id = depts["D5甲部"].id
            cls.dept_b_id = depts["D5乙部"].id
            cls.dept_c_id = depts["D5丙部"].id
            cls.staff_a_id = cls.staff_a.id
            cls.staff_b_id = cls.staff_b.id
            cls.staff_c_id = cls.staff_c.id
            cls.manager_a_id = cls.manager_a.id
            cls.gm_id = cls.gm.id
            cls.super_id = cls.super_user.id

    def _client(self, user_id):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(user_id)
            sess["_fresh"] = True
        return client

    def _body(self, user_id, **params):
        resp = self._client(user_id).get("/customers", query_string=params)
        self.assertEqual(resp.status_code, 200,
                         f"筛选 {params} 应返回 200，实际 {resp.status_code}")
        return resp.get_data(as_text=True)

    # ------------------------------------------------------------ 单条件
    def test_01_stage_single_condition(self):
        body = self._body(self.staff_a_id, stage="意向")
        for name in ("D5北京意向客户", "D5天津意向客户", "D5北京意向客户丙"):
            self.assertIn(name, body, f"stage=意向 应包含 {name}")
        for name in ("D5上海成交客户", "D5北京线索客户甲"):
            self.assertNotIn(name, body, f"stage=意向 不应包含 {name}")
        self.assertIn('<option value="意向" selected>', body, "阶段筛选值应回填")

        body = self._body(self.staff_a_id, stage="成交")
        self.assertIn("D5上海成交客户", body)
        self.assertNotIn("D5北京意向客户", body)

    def test_02_dept_id_single_condition_respects_scope(self):
        # 经理 A：dept_id=B 只能被当作收窄条件，结果为空，不越权显示乙部客户。
        body = self._body(self.manager_a_id, dept_id=self.dept_b_id)
        for name in ("D5北京线索客户", "D5深圳意向客户", "D5北京意向客户乙"):
            self.assertNotIn(f">{name}</a>", body,
                             f"经理 A 不应越权看到 {name}")
        self.assertNotIn("D5乙部", body, "部门下拉不得列出经理无权部门")
        self.assertNotIn("D5丙部", body, "部门下拉不得列出经理无权部门")

        # 经理 A：dept_id=A 正常收窄到本部门。
        body = self._body(self.manager_a_id, dept_id=self.dept_a_id)
        for name in ("D5北京意向客户", "D5上海成交客户", "D5天津意向客户",
                     "D5北京线索客户甲", "D5北京意向客户丙"):
            self.assertIn(name, body, f"经理 A 本部门应包含 {name}")
        for name in ("D5北京线索客户", "D5深圳意向客户", "D5北京意向客户乙",
                     "D5丙部意向客户"):
            self.assertNotIn(f">{name}</a>", body,
                             f"经理 A 不应包含范围外客户 {name}")
        self.assertIn(f'<option value="{self.dept_a_id}" selected>', body,
                      "部门筛选值应回填")

        # 员工 A：同样不能借 dept_id=B 越权。
        body = self._body(self.staff_a_id, dept_id=self.dept_b_id)
        for name in ("D5北京线索客户", "D5深圳意向客户", "D5北京意向客户乙"):
            self.assertNotIn(f">{name}</a>", body,
                             f"员工 A 不应越权看到 {name}")
        for name in ("D5北京意向客户", "D5上海成交客户"):
            self.assertNotIn(f">{name}</a>", body,
                             "员工 A 按乙部过滤时应为空集")
        self.assertNotIn("D5乙部", body, "部门下拉不得列出员工无权部门")

        # 总经理不受部门限制：dept_id=B 能看到乙部，且不混入甲部。
        body = self._body(self.gm_id, dept_id=self.dept_b_id)
        for name in ("D5北京线索客户", "D5深圳意向客户", "D5北京意向客户乙"):
            self.assertIn(name, body, f"总经理按乙部筛选应包含 {name}")
        for name in ("D5北京意向客户", "D5上海成交客户", "D5丙部意向客户"):
            self.assertNotIn(f">{name}</a>", body,
                             f"总经理按乙部筛选不应包含 {name}")
        self.assertIn("D5乙部", body)

    def test_03_region_code_single_condition(self):
        body = self._body(self.staff_a_id, region_code="310000")
        for name in ("D5上海成交客户", "D5北京意向客户丙"):
            self.assertIn(name, body, f"region_code=310000 应包含 {name}")
        for name in ("D5北京意向客户", "D5天津意向客户", "D5北京线索客户甲"):
            self.assertNotIn(f">{name}</a>", body,
                             f"region_code=310000 不应包含 {name}")
        self.assertIn('name="region_code" value="310000"', body, "地区编码应回填")

        # 空值忽略：等同于不加地区条件。
        unfiltered = self._body(self.staff_a_id)
        empty_region = self._body(self.staff_a_id, region_code="")
        for name in ("D5北京意向客户", "D5上海成交客户"):
            self.assertIn(name, unfiltered)
            self.assertIn(name, empty_region)

    # ------------------------------------------------------------ 组合条件
    def test_04_four_conditions_are_and(self):
        """q+stage+dept_id+region_code 四条件同时命中才返回。"""
        body = self._body(
            self.gm_id, q="北京", stage="意向",
            dept_id=self.dept_a_id, region_code="110000")
        self.assertIn("D5北京意向客户", body, "全中样本应返回")
        # 其余四个样本各差一项，必须全部被排除。
        self.assertNotIn("D5天津意向客户", body, "q 不中应排除")
        self.assertNotIn("D5北京线索客户甲", body, "stage 不中应排除")
        self.assertNotIn("D5北京意向客户乙", body, "dept_id 不中应排除")
        self.assertNotIn("D5北京意向客户丙", body, "region_code 不中应排除")
        # 筛选值回填
        self.assertIn('<option value="意向" selected>', body)
        self.assertIn(f'<option value="{self.dept_a_id}" selected>', body)
        self.assertIn('name="region_code" value="110000"', body)

    # ------------------------------------------------------------ 非法参数
    def test_06_export_uses_same_filters(self):
        """导出必须与列表同口径，避免“列表筛了、导出更大”。"""
        from io import BytesIO
        from openpyxl import load_workbook
        resp = self._client(self.gm_id).get("/customers/export", query_string={
            "q": "北京", "stage": "意向", "dept_id": self.dept_a_id,
            "region_code": "110000",
        })
        self.assertEqual(resp.status_code, 200)
        ws = load_workbook(BytesIO(resp.data)).active
        headers = [cell.value for cell in ws[1]]
        idx = headers.index("客户编号")
        nos = {row[idx].value for row in ws.iter_rows(min_row=2)}
        self.assertEqual(nos, {"D5-001"},
                         "导出应按 q+stage+dept+region 收窄到唯一命中")

    def test_05_invalid_stage_and_dept_id_ignored_without_500(self):
        expected = ("D5北京意向客户", "D5上海成交客户", "D5天津意向客户",
                    "D5北京线索客户甲", "D5北京意向客户丙")
        for params in (
            {"stage": "不存在的阶段"},
            {"dept_id": "abc"},
            {"dept_id": "1.5"},
            {"stage": "不存在的阶段", "dept_id": "abc", "region_code": ""},
        ):
            body = self._body(self.staff_a_id, **params)
            for name in expected:
                self.assertIn(name, body,
                              f"非法参数 {params} 应被忽略，仍返回 {name}")
            self.assertNotIn("D5乙部", body)
            self.assertNotIn("D5丙部", body)


if __name__ == "__main__":
    unittest.main()
