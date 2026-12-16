"""客户自定义字段：定义、校验、展示、停用与删除。

盯的是"页面能自己加字段"这件事的行为契约：
1. 定义后立刻出现在登记表单与详情页，不用重启、不用改表
2. 必填 / 类型 / 下拉选项三类校验在服务端生效（不只是前端 required）
3. 日期与数字被规范化后再入库，导入与手工录入同一套口径
4. 改标签不动字段键，历史值仍能读回
5. 停用只影响新录入，历史值保留且详情页仍展示
6. 台账最多追加 3 列，且只取勾了「列表显示」的
7. 删除字段会连值一起清掉
8. 别的部门看不到本部门客户，自然也看不到它的扩展字段

注意：断言用的不是常驻 app_context，而是每个需要查库的地方现开现关。
常驻上下文会让 test_client 的 session_transaction 与外层共享状态，
出现"B 账号访问到 A 客户"这种假象，把真正的越权检查测成通过。
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_fields_test")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from cli.db_init import seed_department_permissions  # noqa: E402
from domain.context import PermissionCode  # noqa: E402
from extensions import db  # noqa: E402
from models import (Customer, CustomField, CustomFieldValue, Dept,  # noqa: E402
                    PermissionGrant, Role, User)
from services import custom_field_service as cf  # noqa: E402

DEPT_A = "字段测试部甲"
DEPT_B = "字段测试部乙"
U_A = "CF0001"
U_B = "CF0002"
PRE = "CFT-"


class CustomFieldTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        with cls.app.app_context():
            init_db()
            admin = User.query.filter_by(username="admin").first()
            admin.must_change_password = False

            depts = {}
            for idx, name in enumerate((DEPT_A, DEPT_B)):
                dept = Dept.query.filter_by(name=name).first()
                if dept is None:
                    dept = Dept(name=name, sort=90 + idx)
                    db.session.add(dept)
                    db.session.commit()
                depts[name] = dept

            role = Role.query.filter_by(name="字段测试角色").first()
            if role is None:
                role = Role(name="字段测试角色")
                db.session.add(role)
                db.session.commit()

            # 权限按部门判定（role_id 不参与），新部门要补一遍默认矩阵
            for dept in depts.values():
                seed_department_permissions(dept.id)
            db.session.commit()

            cls.ids = {}
            for username, real_name, dept_name in (
                    (U_A, "字段测试员工甲", DEPT_A), (U_B, "字段测试员工乙", DEPT_B)):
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

            cls._wipe()

    @classmethod
    def _wipe(cls):
        """只清本文件造的数据（共用测试库，不能动别人的）。"""
        field_ids = [f.id for f in CustomField.query.filter(
            CustomField.label.like(PRE + "%")).all()]
        if field_ids:
            CustomFieldValue.query.filter(
                CustomFieldValue.field_id.in_(field_ids)).delete(synchronize_session=False)
            CustomField.query.filter(
                CustomField.id.in_(field_ids)).delete(synchronize_session=False)
        customer_ids = [c.id for c in Customer.query.filter(
            Customer.name.like("字段测试%")).all()]
        if customer_ids:
            CustomFieldValue.query.filter(
                CustomFieldValue.biz_type == "customer",
                CustomFieldValue.biz_id.in_(customer_ids)).delete(synchronize_session=False)
            Customer.query.filter(
                Customer.id.in_(customer_ids)).delete(synchronize_session=False)
        db.session.commit()

    def setUp(self):
        with self.app.app_context():
            self._wipe()
        self.client = self._client(self.ids[U_A])

    # -------------------------------------------------------------- 辅助

    def _client(self, uid):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(uid)
            sess["_fresh"] = True
        return client

    def _mk(self, **kwargs):
        """建一个字段，返回脱离会话的基本信息（id/key/label）。"""
        payload = {"label": PRE + "字段", "field_type": "text"}
        payload.update(kwargs)
        with self.app.app_context():
            field = cf.create_field("customer", payload)
            return {"id": field.id, "key": field.field_key, "label": field.label}

    def _new_customer(self, name="字段测试客户", values=None):
        data = {"name": name, "type": "企业"}
        data.update(values or {})
        return self.client.post("/customers/new", data=data, follow_redirects=True)

    def _customer_id(self, name="字段测试客户"):
        with self.app.app_context():
            row = Customer.query.filter_by(name=name).first()
            return row.id if row else None

    def _values(self, cid):
        with self.app.app_context():
            return cf.values_of("customer", cid)

    # -------------------------------------------------------------- 定义与渲染

    def test_01_definition_renders_in_form(self):
        field = self._mk(label=PRE + "开户银行")
        body = self.client.get("/customers/new").get_data(as_text=True)
        self.assertIn(PRE + "开户银行", body)
        self.assertIn(f'name="{field["key"]}"', body)

    def test_02_key_is_stable_across_rename(self):
        field = self._mk(label=PRE + "推荐人")
        self._new_customer(values={field["key"]: "张三"})
        with self.app.app_context():
            row = db.session.get(CustomField, field["id"])
            cf.update_field(row, {"label": PRE + "介绍人", "field_type": "text"})
        with self.app.app_context():
            self.assertEqual(db.session.get(CustomField, field["id"]).field_key, field["key"])
            cid = Customer.query.filter_by(name="字段测试客户").first().id
            self.assertEqual(cf.values_of("customer", cid).get(field["key"]), "张三")

    def test_03_duplicate_label_rejected(self):
        self._mk(label=PRE + "重名")
        with self.assertRaises(cf.FieldError):
            self._mk(label=PRE + "重名")

    def test_04_select_needs_options(self):
        with self.assertRaises(cf.FieldError):
            self._mk(label=PRE + "空选项", field_type="select", options_text="")

    # -------------------------------------------------------------- 服务端校验

    def test_05_required_blocks_empty(self):
        field = self._mk(label=PRE + "必填项", required="1")
        self._new_customer(values={field["key"]: ""})
        self.assertIsNone(self._customer_id())

    def test_06_select_out_of_options_rejected(self):
        field = self._mk(label=PRE + "信用等级", field_type="select",
                         options_text="AAA\nAA\nA")
        self._new_customer(values={field["key"]: "BBB"})
        self.assertIsNone(self._customer_id())

    def test_07_date_and_number_normalized(self):
        date_field = self._mk(label=PRE + "合作起始日", field_type="date")
        num_field = self._mk(label=PRE + "员工人数", field_type="number")
        self._new_customer(values={date_field["key"]: "2026年3月1日",
                                   num_field["key"]: "1,200.50"})
        cid = self._customer_id()
        self.assertIsNotNone(cid)
        values = self._values(cid)
        self.assertEqual(values.get(date_field["key"]), "2026-03-01")
        self.assertEqual(values.get(num_field["key"]), "1200.5")

    def test_08_bad_date_rejected(self):
        field = self._mk(label=PRE + "验收日", field_type="date")
        self._new_customer(values={field["key"]: "去年某天"})
        self.assertIsNone(self._customer_id())

    # -------------------------------------------------------------- 停用与删除

    def test_09_disable_keeps_value_and_hides_from_form(self):
        field = self._mk(label=PRE + "已停用项")
        self._new_customer(values={field["key"]: "保留值"})
        cid = self._customer_id()
        with self.app.app_context():
            cf.toggle_field(db.session.get(CustomField, field["id"]))
        body = self.client.get("/customers/new").get_data(as_text=True)
        self.assertNotIn(f'name="{field["key"]}"', body)

        self.assertEqual(self._values(cid).get(field["key"]), "保留值")
        detail = self.client.get(f"/customers/{cid}").get_data(as_text=True)
        self.assertIn("保留值", detail)

    def test_10_list_columns_limited_and_filtered(self):
        for idx in range(4):
            self._mk(label=f"{PRE}列表列{idx}", show_in_list="1")
        self._mk(label=PRE + "不显示列")
        with self.app.app_context():
            cols = cf.list_fields("customer")
            self.assertEqual(len(cols), 3)
            self.assertTrue(all(c.show_in_list for c in cols))

    def test_11_delete_field_purges_values(self):
        field = self._mk(label=PRE + "待删字段")
        self._new_customer(values={field["key"]: "值"})
        cid = self._customer_id()
        self.assertTrue(self._values(cid))
        with self.app.app_context():
            cf.delete_field(db.session.get(CustomField, field["id"]))
        with self.app.app_context():
            self.assertEqual(CustomFieldValue.query.filter_by(
                field_id=field["id"]).count(), 0)

    # -------------------------------------------------------------- 权限

    def test_12_other_dept_cannot_see_customer(self):
        self._new_customer()
        cid = self._customer_id()
        self.assertIsNotNone(cid)
        other = self._client(self.ids[U_B])
        self.assertEqual(other.get(f"/customers/{cid}").status_code, 403)
        body = other.get("/customers").get_data(as_text=True)
        self.assertNotIn("字段测试客户", body)

    def test_13_reserved_label_rejected(self):
        """与导入模板固定列重名会让表头识别二义，直接在定义时就拦住。"""
        with self.assertRaises(cf.FieldError):
            self._mk(label="客户名称")

    def test_14_authorized_admin_can_maintain_and_revoke(self):
        """授权管理员可维护字段定义，授权收回后同一账号立即失去维护权。"""
        def set_grant(enabled):
            with self.app.app_context():
                admin = User.query.filter_by(username="admin").first()
                row = PermissionGrant.query.filter_by(
                    subject_type="user", subject_id=self.ids[U_A],
                    permission_code=PermissionCode.ADMIN_MASTER_DATA,
                ).first()
                if row is None:
                    row = PermissionGrant(
                        subject_type="user", subject_id=self.ids[U_A],
                        permission_code=PermissionCode.ADMIN_MASTER_DATA,
                        granted_by=admin.id,
                    )
                    db.session.add(row)
                row.enabled = enabled
                db.session.commit()

        set_grant(True)
        resp = self.client.post(
            "/customers/fields/new",
            data={"label": PRE + "授权字段", "field_type": "text"},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            self.assertIsNotNone(CustomField.query.filter_by(
                label=PRE + "授权字段").first())

        set_grant(False)
        resp = self.client.post(
            "/customers/fields/new",
            data={"label": PRE + "收回后字段", "field_type": "text"},
        )
        self.assertEqual(resp.status_code, 403)
        with self.app.app_context():
            self.assertIsNone(CustomField.query.filter_by(
                label=PRE + "收回后字段").first())


if __name__ == "__main__":
    unittest.main()
