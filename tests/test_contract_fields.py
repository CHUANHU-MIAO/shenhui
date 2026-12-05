"""合同自定义字段：与客户那套同一份实现、各自独立的键空间。

盯的是"合同台账也能自己加列"这件事的行为契约：
1. 定义后立刻出现在合同登记表单与详情页，不用重启、不用改表
2. 登记 / 编辑合同都能把值写进去，值跟随合同事务（校验失败不留半条合同）
3. 台账按「列表显示」追加列，且与客户字段互不串台
4. 与合同导入固定列（编号、金额……）重名直接拒绝
5. 关掉合同模块后字段设置页一起 404

注意：不常驻 app_context，需要查库的地方现开现关（常驻会让 test_client 会话串号）。
"""
import os
import sys
import unittest
from io import BytesIO
from pathlib import Path

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_contract_fields")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from cli.db_init import seed_department_permissions  # noqa: E402
from extensions import db  # noqa: E402
from models import (Contract, ContractStatusLog, CustomField, CustomFieldValue,  # noqa: E402
                    Customer, Dept, InvoiceContract, Payment, Role, User)
from services import custom_field_service as cf  # noqa: E402

DEPT = "合同字段测试部"
U = "CTF0001"
PRE = "CTF-"
MODULE_OFF_ENV = "SHENHUI_OFF_MODULES"


class ContractCustomFieldTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        with cls.app.app_context():
            init_db()
            dept = Dept.query.filter_by(name=DEPT).first()
            if dept is None:
                dept = Dept(name=DEPT, sort=95)
                db.session.add(dept)
                db.session.commit()
            role = Role.query.filter_by(name="合同字段测试角色").first()
            if role is None:
                role = Role(name="合同字段测试角色")
                db.session.add(role)
                db.session.commit()
            seed_department_permissions(dept.id)
            user = User.query.filter_by(username=U).first()
            if user is None:
                user = User(username=U, real_name="合同字段测试员工", dept_id=dept.id,
                            role_id=role.id, password_hash="x", status="启用",
                            must_change_password=False)
                db.session.add(user)
            user.dept_id = dept.id
            user.must_change_password = False
            db.session.commit()
            cls.uid = user.id
            cls._wipe()

    @classmethod
    def _wipe(cls):
        """只清本文件造的数据。"""
        for biz in ("contract", "customer"):
            field_ids = [f.id for f in CustomField.query.filter(
                CustomField.biz_type == biz,
                CustomField.label.like(PRE + "%")).all()]
            if field_ids:
                CustomFieldValue.query.filter(
                    CustomFieldValue.field_id.in_(field_ids)).delete(synchronize_session=False)
                CustomField.query.filter(
                    CustomField.id.in_(field_ids)).delete(synchronize_session=False)
        contract_ids = [c.id for c in Contract.query.filter(
            Contract.name.like("合同字段测试%")).all()]
        if contract_ids:
            CustomFieldValue.query.filter(
                CustomFieldValue.biz_type == "contract",
                CustomFieldValue.biz_id.in_(contract_ids)).delete(synchronize_session=False)
            # 先清引用合同的三张子表，否则外键约束挡住删除
            for model in (ContractStatusLog, InvoiceContract, Payment):
                model.query.filter(model.contract_id.in_(contract_ids)).delete(
                    synchronize_session=False)
            Contract.query.filter(Contract.id.in_(contract_ids)).delete(
                synchronize_session=False)
        # PostgreSQL 强制外键：删客户前先断开可能的合同引用。
        stale_customer_ids = [c.id for c in Customer.query.filter(
            Customer.name.like("合同字段测试%")).all()]
        if stale_customer_ids:
            Contract.query.filter(Contract.customer_id.in_(stale_customer_ids)).update(
                {Contract.customer_id: None}, synchronize_session=False)
            Customer.query.filter(Customer.id.in_(stale_customer_ids)).delete(
                synchronize_session=False)
        db.session.commit()

    def setUp(self):
        with self.app.app_context():
            self._wipe()
        os.environ.pop(MODULE_OFF_ENV, None)
        self.client = self.app.test_client()
        with self.client.session_transaction() as sess:
            sess["_user_id"] = str(self.uid)
            sess["_fresh"] = True

    # -------------------------------------------------------------- 辅助

    def _mk(self, label=None, biz="contract", **kwargs):
        payload = {"label": label or (PRE + "字段"), "field_type": "text"}
        payload.update(kwargs)
        with self.app.app_context():
            field = cf.create_field(biz, payload)
            return {"id": field.id, "key": field.field_key, "label": field.label}

    def _new_contract(self, name="合同字段测试合同", values=None, expect_ok=True):
        data = {"name": name, "counterparty": "合同字段测试甲方有限公司",
                "type": "销售合同", "amount": "1000.00"}
        data.update(values or {})
        resp = self.client.post("/contracts/new", data=data, follow_redirects=True)
        if expect_ok:
            self.assertEqual(resp.status_code, 200)
        return resp

    def _contract(self, name="合同字段测试合同"):
        with self.app.app_context():
            row = Contract.query.filter_by(name=name).first()
            return row

    def _values(self, cid):
        with self.app.app_context():
            return cf.values_of("contract", cid)

    # -------------------------------------------------------------- 定义与渲染

    def test_01_definition_renders_in_contract_form(self):
        field = self._mk(label=PRE + "项目编号")
        body = self.client.get("/contracts/new").get_data(as_text=True)
        self.assertIn(PRE + "项目编号", body)
        self.assertIn(f'name="{field["key"]}"', body)
        self.assertIn("扩展信息", body)

    def test_02_saved_on_create_and_shown_in_detail(self):
        field = self._mk(label=PRE + "付款节点")
        self._new_contract(values={field["key"]: "3-6-1"})
        row = self._contract()
        self.assertIsNotNone(row)
        self.assertEqual(self._values(row.id).get(field["key"]), "3-6-1")
        detail = self.client.get(f"/contracts/{row.id}").get_data(as_text=True)
        self.assertIn("付款节点", detail)
        self.assertIn("3-6-1", detail)

    def test_03_saved_on_edit(self):
        field = self._mk(label=PRE + "履约保证金", field_type="number")
        self._new_contract()
        row = self._contract()
        resp = self.client.post(
            f"/contracts/{row.id}/edit",
            data={"name": row.name, "counterparty": row.counterparty, "type": "销售合同",
                  "amount": "1000.00", field["key"]: "12,000"},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._values(row.id).get(field["key"]), "12000")

    def test_04_list_column(self):
        field = self._mk(label=PRE + "项目编号", show_in_list="1")
        self._new_contract(values={field["key"]: "P-2026-01"})
        body = self.client.get("/contracts").get_data(as_text=True)
        self.assertIn(PRE + "项目编号", body)
        self.assertIn("P-2026-01", body)

    def test_05_not_in_list_when_unchecked(self):
        field = self._mk(label=PRE + "仅详情字段")
        self._new_contract(values={field["key"]: "隐藏值"})
        body = self.client.get("/contracts").get_data(as_text=True)
        self.assertNotIn("隐藏值", body)

    # -------------------------------------------------------------- 服务端校验

    def test_06_required_blocks_create(self):
        field = self._mk(label=PRE + "必填项", required="1")
        resp = self._new_contract(values={field["key"]: ""}, expect_ok=False)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("为必填", resp.get_data(as_text=True))
        self.assertIsNone(self._contract())

    def test_07_select_out_of_options_rejected(self):
        field = self._mk(label=PRE + "合同来源", field_type="select",
                         options_text="招标\n议标\n直接委托")
        self._new_contract(values={field["key"]: "捡来的"}, expect_ok=False)
        self.assertIsNone(self._contract())

    def test_08_date_normalized(self):
        field = self._mk(label=PRE + "验收日", field_type="date")
        self._new_contract(values={field["key"]: "2026年3月1日"})
        row = self._contract()
        self.assertEqual(self._values(row.id).get(field["key"]), "2026-03-01")

    # -------------------------------------------------------------- 键空间隔离

    def test_09_same_label_allowed_and_fields_isolated(self):
        """同名标签可以在客户、合同各建一个；字段键空间也各自独立（都从 cf_0001 起）。"""
        self._mk(label=PRE + "项目编号", biz="contract")
        self._mk(label=PRE + "项目编号", biz="customer")
        self._mk(label=PRE + "客户独有", biz="customer")
        with self.app.app_context():
            self.assertEqual([f.label for f in cf.form_fields("contract")],
                             [PRE + "项目编号"])
            # 客户那边可能有别的测试留下的字段，这里只断言同名字段在两边都建成功
            self.assertIn(PRE + "项目编号",
                          [f.label for f in cf.form_fields("customer")])
            self.assertNotIn(PRE + "客户独有",
                             [f.label for f in cf.form_fields("contract")])
        body = self.client.get("/contracts/new").get_data(as_text=True)
        self.assertIn(PRE + "项目编号", body)
        self.assertNotIn(PRE + "客户独有", body)

    def test_10_reserved_label_rejected(self):
        """与合同导入固定列重名会让表头识别二义。"""
        with self.assertRaises(cf.FieldError):
            self._mk(label="编号")
        with self.assertRaises(cf.FieldError):
            self._mk(label="金额")

    def test_11_disable_keeps_value(self):
        field = self._mk(label=PRE + "停用项")
        self._new_contract(values={field["key"]: "保留值"})
        row = self._contract()
        with self.app.app_context():
            cf.toggle_field(db.session.get(CustomField, field["id"]))
        body = self.client.get("/contracts/new").get_data(as_text=True)
        self.assertNotIn(f'name="{field["key"]}"', body)
        self.assertEqual(self._values(row.id).get(field["key"]), "保留值")
        self.assertIn("保留值", self.client.get(f"/contracts/{row.id}").get_data(as_text=True))

    # -------------------------------------------------------------- 交付裁剪

    def test_12_module_off_hides_contract_fields(self):
        os.environ[MODULE_OFF_ENV] = "contract"
        try:
            self.assertEqual(self.client.get("/contracts/fields").status_code, 404)
        finally:
            os.environ.pop(MODULE_OFF_ENV)
        self.assertEqual(self.client.get("/contracts/fields").status_code, 200)

    def test_13_fields_page_renders_both_biz(self):
        self._mk(label=PRE + "合同页字段", biz="contract")
        body = self.client.get("/contracts/fields").get_data(as_text=True)
        self.assertIn("合同自定义字段", body)
        self.assertIn(PRE + "合同页字段", body)
        # 客户页不应出现合同字段
        self.assertNotIn(PRE + "合同页字段",
                         self.client.get("/customers/fields").get_data(as_text=True))

    # -------------------------------------------------------------- 导出

    def test_14_export_includes_fields(self):
        """台账导出与列表同口径：启用字段全部追加成列，不只勾了「列表显示」的。"""
        listed = self._mk(label=PRE + "项目编号", show_in_list="1")
        hidden = self._mk(label=PRE + "内部备注")
        self._new_contract(values={listed["key"]: "P-2026-09", hidden["key"]: "仅内部"})
        resp = self.client.get("/contracts/export")
        self.assertEqual(resp.status_code, 200)
        wb = load_workbook(BytesIO(resp.data))
        ws = wb.active
        headers = [cell.value for cell in ws[1]]
        self.assertIn(PRE + "项目编号", headers)
        self.assertIn(PRE + "内部备注", headers)
        col = headers.index(PRE + "内部备注") + 1
        self.assertIn("仅内部",
                      [ws.cell(row=r, column=col).value for r in range(2, ws.max_row + 1)])


if __name__ == "__main__":
    unittest.main()
