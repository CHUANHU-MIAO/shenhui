"""客户批量导入导出：模板、预览校验、确认写入、导出范围。

覆盖的是"批量操作不出错账"的底线：
1. 模板表头与解析口径同源，自定义字段自动出现在列尾
2. 预览阶段不写库——用户没点确认，库里一条都不能多
3. 编号 / 信用代码重复、名称为空、必填自定义字段为空 → 该行跳过，其他行照常
4. 字典值写错不阻止导入，但会被纠正并在预览里说明（类型留空、等级按 B）
5. 确认后只写通过校验的行，客户落在导入人部门
6. 导出按当前筛选走，且只导出本部门可见范围，包含自定义字段列
"""
import io
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_import_test")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from openpyxl import Workbook, load_workbook  # noqa: E402

from app import create_app, init_db  # noqa: E402
from cli.db_init import seed_department_permissions  # noqa: E402
from extensions import db  # noqa: E402
from models import (  # noqa: E402
    Contract, Customer, CustomField, CustomFieldValue, Dept, Role, User,
)
from services import custom_field_service as cf  # noqa: E402

DEPT_A = "导入测试部甲"
DEPT_B = "导入测试部乙"
U_A = "CI0001"
U_B = "CI0002"
F_PRE = "CIT-"
C_PRE = "导入测试客户"


def _xlsx(rows):
    wb = Workbook()
    ws = wb.active
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


class CustomerImportTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        with cls.app.app_context():
            init_db()
            User.query.filter_by(username="admin").first().must_change_password = False

            depts = {}
            for idx, name in enumerate((DEPT_A, DEPT_B)):
                dept = Dept.query.filter_by(name=name).first()
                if dept is None:
                    dept = Dept(name=name, sort=88 + idx)
                    db.session.add(dept)
                    db.session.commit()
                depts[name] = dept
                seed_department_permissions(dept.id)
            db.session.commit()

            role = Role.query.filter_by(name="导入测试角色").first()
            if role is None:
                role = Role(name="导入测试角色")
                db.session.add(role)
                db.session.commit()

            cls.ids, cls.dept_ids = {}, {}
            for username, real_name, dept_name in (
                    (U_A, "导入测试员工甲", DEPT_A), (U_B, "导入测试员工乙", DEPT_B)):
                user = User.query.filter_by(username=username).first()
                if user is None:
                    user = User(username=username, real_name=real_name,
                                dept_id=depts[dept_name].id, role_id=role.id,
                                password_hash="x", status="启用",
                                must_change_password=False)
                    db.session.add(user)
                user.dept_id = depts[dept_name].id
                user.must_change_password = False
                db.session.commit()
                cls.ids[username] = user.id
                cls.dept_ids[username] = depts[dept_name].id

            cls._wipe()

    @classmethod
    def _wipe(cls):
        field_ids = [f.id for f in CustomField.query.filter(
            CustomField.label.like(F_PRE + "%")).all()]
        if field_ids:
            CustomFieldValue.query.filter(
                CustomFieldValue.field_id.in_(field_ids)).delete(synchronize_session=False)
            CustomField.query.filter(
                CustomField.id.in_(field_ids)).delete(synchronize_session=False)
        customer_ids = [c.id for c in Customer.query.filter(
            Customer.name.like(C_PRE + "%")).all()]
        if customer_ids:
            CustomFieldValue.query.filter(
                CustomFieldValue.biz_type == "customer",
                CustomFieldValue.biz_id.in_(customer_ids)).delete(synchronize_session=False)
            # 共用测试库里别的用例可能挂了合同，先解开外键再删客户
            Contract.query.filter(Contract.customer_id.in_(customer_ids)).update(
                {"customer_id": None}, synchronize_session=False)
            Customer.query.filter(
                Customer.id.in_(customer_ids)).delete(synchronize_session=False)
        db.session.commit()

    def setUp(self):
        with self.app.app_context():
            self._wipe()
        self.client = self._client(self.ids[U_A])

    def _client(self, uid):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(uid)
            sess["_fresh"] = True
        return client

    def _mk_field(self, label, field_type="text", **kwargs):
        payload = {"label": F_PRE + label, "field_type": field_type}
        payload.update(kwargs)
        with self.app.app_context():
            field = cf.create_field("customer", payload)
            return field.field_key

    def _upload(self, rows):
        return self.client.post(
            "/customers/import", data={"file": (_xlsx(rows), "customers.xlsx")},
            content_type="multipart/form-data")

    def _token(self, body):
        found = re.search(r'name="token" value="([^"]+)"', body)
        return found.group(1) if found else None

    # -------------------------------------------------------------- 模板

    def test_01_template_headers_include_custom_fields(self):
        self._mk_field("开户银行")
        self._mk_field("信用等级", field_type="select", options_text="AAA\nAA")
        resp = self.client.get("/customers/import/template")
        self.assertEqual(resp.status_code, 200)
        ws = load_workbook(io.BytesIO(resp.data)).active
        headers = [c.value for c in ws[1]]
        self.assertIn("客户名称", headers)
        self.assertIn(F_PRE + "开户银行", headers)
        self.assertIn(F_PRE + "信用等级", headers)
        self.assertEqual(headers[-1], F_PRE + "信用等级")

    # -------------------------------------------------------------- 预览

    def test_02_preview_does_not_write(self):
        rows = [["客户名称", "统一社会信用代码"],
                [C_PRE + "甲", "91130400CIT00001X"]]
        body = self._upload(rows).get_data(as_text=True)
        self.assertIn("导入预览", body)
        self.assertIsNotNone(self._token(body))
        with self.app.app_context():
            self.assertIsNone(Customer.query.filter_by(name=C_PRE + "甲").first())

    def test_03_preview_flags_duplicates_and_missing_name(self):
        with self.app.app_context():
            db.session.add(Customer(
                customer_no="KH-CIT-0001", name=C_PRE + "已存在",
                dept_id=self.dept_ids[U_A], owner_id=self.ids[U_A]))
            db.session.commit()

        rows = [
            ["客户名称", "客户编号", "统一社会信用代码"],
            [C_PRE + "甲", "", "91130400CIT00002X"],
            [C_PRE + "重复编号", "KH-CIT-0001", ""],
            [C_PRE + "重复代码", "", "91130400CIT00002X"],
            ["", "", ""],
            ["", "", "91130400CIT00003X"],
        ]
        body = self._upload(rows).get_data(as_text=True)
        self.assertIn("客户编号 KH-CIT-0001 已存在", body)   # 与库内重复
        self.assertIn("文件内信用代码", body)                # 文件内两行撞同一代码
        self.assertIn("客户名称为空", body)
        self.assertIn("可导入", body)

    def test_04_unknown_headers_reported(self):
        rows = [["客户名称", "莫名其妙的列"], [C_PRE + "甲", "x"]]
        body = self._upload(rows).get_data(as_text=True)
        self.assertIn("没认出来", body)
        self.assertIn("莫名其妙的列", body)

    def test_05_bad_dict_values_are_corrected(self):
        rows = [["客户名称", "客户类型", "客户等级", "状态"],
                [C_PRE + "甲", "外星类型", "Z", "已跑路"]]
        body = self._upload(rows).get_data(as_text=True)
        self.assertIn("不在字典内", body)
        self.assertIn("无法识别", body)

    def test_06_required_custom_field_blocks_row(self):
        key = self._mk_field("必填扩展", required="1")
        rows = [["客户名称", F_PRE + "必填扩展"],
                [C_PRE + "甲", ""]]
        body = self._upload(rows).get_data(as_text=True)
        self.assertIn("为必填", body)
        token = self._token(body)
        confirm = self.client.post("/customers/import/confirm",
                                   data={"token": token}, follow_redirects=True)
        self.assertIn("成功导入", confirm.get_data(as_text=True))
        with self.app.app_context():
            self.assertIsNone(Customer.query.filter_by(name=C_PRE + "甲").first())
        self.assertTrue(key)

    # -------------------------------------------------------------- 确认写入

    def test_07_confirm_writes_only_valid_rows(self):
        key = self._mk_field("开户银行")
        rows = [
            ["客户名称", "客户类型", "客户等级", "负责人", F_PRE + "开户银行"],
            [C_PRE + "甲", "企业", "A", "导入测试员工甲", "工商银行"],
            [C_PRE + "乙", "外星类型", "", "查无此人", "建设银行"],
        ]
        body = self._upload(rows).get_data(as_text=True)
        token = self._token(body)
        self.assertIsNotNone(token)

        result = self.client.post("/customers/import/confirm",
                                  data={"token": token}, follow_redirects=True)
        self.assertIn("成功导入", result.get_data(as_text=True))

        with self.app.app_context():
            a = Customer.query.filter_by(name=C_PRE + "甲").first()
            b = Customer.query.filter_by(name=C_PRE + "乙").first()
            self.assertIsNotNone(a)
            self.assertIsNotNone(b)
            self.assertTrue(a.customer_no.startswith("KH-"))
            self.assertEqual(a.dept_id, self.dept_ids[U_A])
            self.assertEqual(a.level, "A")
            # 字典值写错：类型留空、等级按 B、负责人落在导入人身上
            self.assertIsNone(b.type)
            self.assertEqual(b.level, "B")
            self.assertEqual(b.owner_id, self.ids[U_A])
            values = cf.values_of("customer", a.id)
            self.assertEqual(values.get(key), "工商银行")

    def test_08_confirm_rejects_wrong_token(self):
        rows = [["客户名称"], [C_PRE + "甲"]]
        self._upload(rows)
        resp = self.client.post("/customers/import/confirm",
                                data={"token": "not-the-token"}, follow_redirects=True)
        self.assertIn("预览已失效", resp.get_data(as_text=True))

    # -------------------------------------------------------------- 导出

    def test_09_export_scoped_and_filtered(self):
        key = self._mk_field("开户银行")
        with self.app.app_context():
            # 本部门两条（不同类型）+ 别部门一条
            db.session.add_all([
                Customer(customer_no="KH-CIT-1001", name=C_PRE + "企业甲", type="企业",
                         region="河北省 邯郸市", dept_id=self.dept_ids[U_A],
                         owner_id=self.ids[U_A], owner_name="导入测试员工甲"),
                Customer(customer_no="KH-CIT-1002", name=C_PRE + "个人乙", type="个人",
                         dept_id=self.dept_ids[U_A], owner_id=self.ids[U_A]),
                Customer(customer_no="KH-CIT-1003", name=C_PRE + "外部门丙", type="企业",
                         dept_id=self.dept_ids[U_B], owner_id=self.ids[U_B]),
            ])
            db.session.commit()
            target = Customer.query.filter_by(name=C_PRE + "企业甲").first()
            cf.save_values("customer", target.id, {key: "中国银行"},
                           cleaned={key: "中国银行"})
            db.session.commit()

        resp = self.client.get("/customers/export?type=企业")
        self.assertEqual(resp.status_code, 200)
        ws = load_workbook(io.BytesIO(resp.data)).active
        headers = [c.value for c in ws[1]]
        self.assertIn(F_PRE + "开户银行", headers)
        names = [row[0] for row in ws.iter_rows(min_row=2, values_only=True)]
        self.assertIn(C_PRE + "企业甲", names)
        self.assertNotIn(C_PRE + "个人乙", names)      # 类型筛选生效
        self.assertNotIn(C_PRE + "外部门丙", names)    # 数据范围生效

        row = next(r for r in ws.iter_rows(min_row=2, values_only=True)
                   if r[0] == C_PRE + "企业甲")
        self.assertEqual(row[headers.index(F_PRE + "开户银行")], "中国银行")


if __name__ == "__main__":
    unittest.main()
