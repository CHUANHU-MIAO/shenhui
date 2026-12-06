"""第三步界面统一后的渲染契约（列表 / 表单 / 详情 / 应收账龄）。

这些断言盯的是"页面骨架"这一层的行为，不是像素：
1. 客户列表的类型筛选真的传到后端并生效（模板此前没接这个参数）
2. 应收账龄的统计卡固定六张——「无到期日」并进未逾期卡的副标注，
   不能占第七张卡（7 张在 4 列栅格里会排成 4+3，末行留白）
3. 金额合计走 Decimal，页面上不出现浮点尾巴
4. 详情页与表单页的公共骨架（页头、吸底保存栏、分节）确实渲染出来
5. 权限不足时列表页仍是 403，不会被骨架改动带成 200
"""
import sys
import unittest
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_ui_test")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import Contract, Customer, Dept, Permission, Role, User  # noqa: E402

DEPT = "界面测试部"
DEPT2 = "界面无权限部"
U_MAIN = "UI0001"
U_BLIND = "UI0002"


class UiSkeletonTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        today = date.today()
        with cls.app.app_context():
            init_db()
            admin = User.query.filter_by(username="admin").first()
            admin.must_change_password = False

            dept = Dept.query.filter_by(name=DEPT).first()
            if dept is None:
                dept = Dept(name=DEPT, sort=96)
                db.session.add(dept)
                db.session.commit()

            role = Role.query.filter_by(name="界面测试角色").first()
            if role is None:
                role = Role(name="界面测试角色")
                db.session.add(role)
                db.session.commit()

            main = User.query.filter_by(username=U_MAIN).first()
            if main is None:
                main = User(username=U_MAIN, real_name="界面测试员工",
                            dept_id=dept.id, role_id=role.id,
                            password_hash="x", status="启用",
                            must_change_password=False)
                db.session.add(main)
                db.session.commit()

            # 权限按部门判定，同部门必然同权限：无权限账号单独放一个部门
            blind_dept = Dept.query.filter_by(name=DEPT2).first()
            if blind_dept is None:
                blind_dept = Dept(name=DEPT2, sort=95)
                db.session.add(blind_dept)
                db.session.commit()

            blind = User.query.filter_by(username=U_BLIND).first()
            if blind is None:
                blind = User(username=U_BLIND, real_name="无权限员工",
                             dept_id=blind_dept.id, role_id=role.id,
                             password_hash="x", status="启用",
                             must_change_password=False)
                db.session.add(blind)
                db.session.commit()
            elif blind.dept_id != blind_dept.id:
                blind.dept_id = blind_dept.id
                db.session.commit()

            # init-db 会给部门补齐默认权限行，这里每次运行都显式撤掉客户的权限
            Permission.query.filter_by(dept_id=blind_dept.id,
                                       module="customer").delete()
            db.session.commit()

            # 只给主账号客户/合同/时效的查看权限，不给「客户编辑」
            for module, action in (("customer", "view"), ("contract", "view"),
                                   ("expiry", "view"), ("supplier", "view")):
                key = (role.id, module, action)
                if not Permission.query.filter_by(
                        role_id=role.id, module=module, action=action).first():
                    db.session.add(Permission(role_id=role.id, module=module,
                                              action=action, allowed=True))

            for name, ctype in (("界面测试甲公司", "企业客户"),
                                ("界面测试乙公司", "个人客户")):
                if not Customer.query.filter_by(name=name).first():
                    db.session.add(Customer(
                        customer_no="KH-UI-%04d" % (abs(hash(name)) % 9999),
                        name=name, type=ctype, status="合作中",
                        region="河北省 邯郸市", dept_id=dept.id,
                        owner_id=main.id, owner_name=main.real_name))
            # 合同行是幂等 upsert，但**相对日期必须每次运行重算**：
            # 若只在首次创建时算一次，第二天账龄就 +1，`test_06` 断言「40 天」
            # 会隔日必红（D81，2026-12-06 实际踩到：库里是 12-05 建的 41 天行）。
            contract = Contract.query.filter_by(contract_no="HT-UI-0001").first()
            if contract is None:
                contract = Contract(contract_no="HT-UI-0001", name="界面测试合同",
                                    type="销售合同", amount=Decimal("10000.00"),
                                    status="active")
                db.session.add(contract)
            contract.dept_id = dept.id
            contract.owner_id = main.id
            contract.owner_name = main.real_name
            contract.end_date = today - timedelta(days=40)   # 账龄 40 天 → 31-60 天桶
            contract.sign_date = today - timedelta(days=60)
            db.session.commit()
            cls.main_id = main.id
            cls.blind_id = blind.id

    def _client(self, uid):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(uid)
            sess["_fresh"] = True
        return client

    # -------------------------------------------------------------- 列表页

    def test_01_customer_list_type_filter(self):
        """客户列表接上了 type 筛选：筛选后只剩该类型的客户。"""
        client = self._client(self.main_id)
        body = client.get("/customers?type=企业客户").get_data(as_text=True)
        self.assertIn("界面测试甲公司", body)
        self.assertNotIn("界面测试乙公司", body, "个人客户不该出现在企业客户筛选结果里")

    def test_02_customer_list_uses_page_head_and_scroll_table(self):
        """列表页统一骨架：页头 + 定高滚动表格（粘性表头靠它生效）。"""
        client = self._client(self.main_id)
        body = client.get("/customers").get_data(as_text=True)
        self.assertIn('class="page-head"', body)
        self.assertIn("tbl-scroll", body)
        self.assertIn('class="fbar"', body)

    def test_03_list_without_permission_is_forbidden(self):
        """骨架改动不能把无权限的列表页带成 200。"""
        client = self._client(self.blind_id)
        self.assertEqual(client.get("/customers").status_code, 403)

    # ------------------------------------------------------------ 应收账龄

    def test_04_aging_cards_are_six(self):
        """账龄统计卡固定六张：「无到期日」不单独占卡。"""
        client = self._client(self.main_id)
        body = client.get("/receivables").get_data(as_text=True)
        self.assertIn('class="stats six"', body)
        self.assertEqual(body.count('class="stat '), 6,
                         "应收账龄应恰好六张统计卡（未逾期 + 5 个账龄桶）")
        # 「无到期日」可以作为副标注出现，但不能成为独立卡片的标签
        self.assertNotIn('<span class="label">无到期日</span>', body)

    def test_05_aging_amount_is_decimal_clean(self):
        """金额合计不出浮点尾巴（保留两位小数的字符串，不是一串二进制尾巴）。"""
        client = self._client(self.main_id)
        body = client.get("/receivables").get_data(as_text=True)
        self.assertIn("10,000.00", body)
        self.assertNotIn("10,000.000000", body)
        self.assertNotIn("999999", body)

    def test_06_aging_bucket_hits_right_column(self):
        """到期 40 天前 → 账龄 40 天 → 落 31-60 天桶。"""
        client = self._client(self.main_id)
        body = client.get("/receivables").get_data(as_text=True)
        self.assertIn("40 天", body)
        self.assertIn("31-60天", body)

    # -------------------------------------------------------- 表单与详情骨架

    def test_07_forms_have_sections_and_sticky_save(self):
        """表单页三段式骨架：分节编号 + 吸底保存栏。"""
        client = self._client(self.main_id)
        for path in ("/customers/new", "/suppliers/new", "/expiry/new"):
            body = client.get(path).get_data(as_text=True)
            self.assertIn('class="fsec"', body, path)
            self.assertIn('class="fsh"', body, path)
            self.assertIn('class="fcatch"', body, path)

    def test_08_form_head_has_no_duplicate_cancel(self):
        """页头不再重复放「取消」，动作统一收在吸底栏里。"""
        client = self._client(self.main_id)
        body = client.get("/customers/new").get_data(as_text=True)
        head = body.split('class="page-head"', 1)[1].split("</div>\n</div>", 1)[0]
        self.assertNotIn("取消", head, "页头不应再出现取消按钮")

    def test_09_detail_pages_render(self):
        """详情页能正常渲染（骨架改动后不失联）。"""
        client = self._client(self.main_id)
        with self.app.app_context():
            cid = Customer.query.filter_by(name="界面测试甲公司").first().id
            kid = Contract.query.filter_by(contract_no="HT-UI-0001").first().id
        for path in (f"/customers/{cid}", f"/contracts/{kid}"):
            r = client.get(path)
            self.assertEqual(r.status_code, 200, path)

    def test_10_handover_shows_transfer_form_when_has_records(self):
        """名下有记录时给出转交表单与执行按钮（与 0 条时的空状态互补）。"""
        client = self._client(self.main_id)
        body = client.get(f"/admin/handover?from_user_id={self.main_id}").get_data(as_text=True)
        self.assertIn("执行转交", body)
        self.assertIn('id="hoForm"', body)
        self.assertIn("选择接收人", body)


if __name__ == "__main__":
    unittest.main()
