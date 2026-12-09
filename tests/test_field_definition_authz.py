"""D47 验收：自定义字段「定义」的维护入口只给系统管理员（超管）。

复现的漏洞
----------
自定义字段的定义（新建 / 编辑 / 启停 / 删除）是全局口径：改一个字段会同时改变所有
人的登记表单、台账列、导入模板与导出表头，删除还会连已填数据一起清掉。修复前这四个
写路由只校验 ``customer:edit`` / ``contract:edit``，任何持有模块编辑权的员工都能加删
字段，等于把「全局配置」下放成了「部门日常编辑」。

本文件钉死修复后的边界（全部走 HTTP 路由 + 真实会话，不 mock 权限函数）：

1. 持 ``customer:edit`` 的普通员工调用四个客户字段写接口 → 403，且字段定义零变更；
2. 超管调用四个客户字段写接口 → 成功且立刻生效；
3. 合同字段写接口同样只允许超管（持 ``contract:edit`` 的员工一律 403）；
4. 普通员工访问字段列表页仍 200，只读表格可见，但不再渲染新建 / 编辑 / 启停 / 删除入口。

判定口径与 ``blueprints/settings.py`` 的 ``admin_required`` 一致：同一个
``decorators.is_super_admin``，不按角色名另写一套。

环境隔离按 D25 / ``tests/_env.py``：``setup_env`` 在 ``import app`` 之前硬赋值
``SHENHUI_DATA_DIR`` 并清掉外层连接串。库名 ``runtime_w12_fielddef``（已建好，跑完不清库）。
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_w12_fielddef")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from cli.db_init import seed_department_permissions  # noqa: E402
from config import STAFF, SUPER_ADMIN  # noqa: E402
from extensions import db  # noqa: E402
from models import CustomField, CustomFieldValue, Dept, Role, User  # noqa: E402
from services import custom_field_service as cf  # noqa: E402

DEPT = "D47字段定义测试部"
U_STAFF = "D47STAFF"
PRE = "D47-"

#: 客户 / 合同的四个写接口（与 BIZ_PAGES 的 endpoints 同口径）
WRITE_PATHS = {
    "customer": {
        "create": "/customers/fields/new",
        "edit": "/customers/fields/{fid}/edit",
        "toggle": "/customers/fields/{fid}/toggle",
        "delete": "/customers/fields/{fid}/delete",
        "list": "/customers/fields",
    },
    "contract": {
        "create": "/contracts/fields/new",
        "edit": "/contracts/fields/{fid}/edit",
        "toggle": "/contracts/fields/{fid}/toggle",
        "delete": "/contracts/fields/{fid}/delete",
        "list": "/contracts/fields",
    },
}


class FieldDefinitionAuthzTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        with cls.app.app_context():
            init_db()

            dept = Dept.query.filter_by(name=DEPT).first()
            if dept is None:
                dept = Dept(name=DEPT, sort=97, dept_type="sales")
                db.session.add(dept)
                db.session.commit()
            # 默认矩阵全开，员工因此真实持有 customer:edit / contract:edit：
            # 403 只可能来自「定义维护仅超管」，不会是被模块权限顺手挡住。
            seed_department_permissions(dept.id)

            role = Role.query.filter_by(name=STAFF).first()
            if role is None:
                role = Role(name=STAFF)
                db.session.add(role)
                db.session.commit()

            staff = User.query.filter_by(username=U_STAFF).first()
            if staff is None:
                staff = User(username=U_STAFF, real_name="D47字段定义员工",
                             dept_id=dept.id, role_id=role.id,
                             password_hash="x", status="启用",
                             must_change_password=False)
                db.session.add(staff)
            staff.dept_id = dept.id
            staff.role_id = role.id
            staff.status = "启用"
            staff.must_change_password = False

            admin = User.query.filter_by(username="admin").first()
            admin.must_change_password = False
            db.session.commit()

            cls.staff_id = staff.id
            cls.admin_id = admin.id

            # 前置校验：员工确实有模块编辑权，超管确实是超管，否则下面的 403 是假绿。
            assert staff.has_permission("customer", "edit")
            assert staff.has_permission("contract", "edit")
            assert staff.role.name != SUPER_ADMIN
            assert admin.role.name == SUPER_ADMIN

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
        db.session.commit()

    def setUp(self):
        with self.app.app_context():
            self._wipe()
        self.staff = self._client(self.staff_id)
        self.admin = self._client(self.admin_id)

    # -------------------------------------------------------------- 辅助

    def _client(self, uid):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(uid)
            sess["_fresh"] = True
        return client

    def _mk(self, biz="customer", **kwargs):
        """造一个字段（直接走服务层，测的是路由授权而不是创建逻辑）。"""
        payload = {"label": PRE + "既有字段", "field_type": "text"}
        payload.update(kwargs)
        with self.app.app_context():
            field = cf.create_field(biz, payload)
            return {"id": field.id, "key": field.field_key, "label": field.label}

    def _snapshot(self, biz):
        """字段定义快照：任何一条有变化都说明越权请求落库了。"""
        with self.app.app_context():
            rows = CustomField.query.filter_by(biz_type=biz).order_by(
                CustomField.id).all()
            return [(r.id, r.label, r.field_key, r.field_type, r.status,
                     r.sort, bool(r.required), bool(r.show_in_list)) for r in rows]

    def _field(self, fid):
        with self.app.app_context():
            row = db.session.get(CustomField, fid)
            if row is None:
                return None
            return {"label": row.label, "key": row.field_key, "status": row.status}

    def _count(self, biz):
        with self.app.app_context():
            return CustomField.query.filter_by(biz_type=biz).count()

    def _create_payload(self, label=None, **kwargs):
        payload = {"label": label or (PRE + "新建字段"), "field_type": "text"}
        payload.update(kwargs)
        return payload

    # ------------------------------------- 1. 普通员工的四个客户字段写接口全 403

    def test_01_staff_customer_field_writes_are_403_and_change_nothing(self):
        field = self._mk("customer", label=PRE + "员工改不动")
        before = self._snapshot("customer")
        paths = WRITE_PATHS["customer"]

        resp = self.staff.post(paths["create"],
                               data=self._create_payload(PRE + "员工偷建"))
        self.assertEqual(resp.status_code, 403, "新建客户字段必须仅超管可用")

        resp = self.staff.post(paths["edit"].format(fid=field["id"]),
                               data={"label": PRE + "员工改名", "field_type": "text"})
        self.assertEqual(resp.status_code, 403, "编辑客户字段必须仅超管可用")

        resp = self.staff.post(paths["toggle"].format(fid=field["id"]))
        self.assertEqual(resp.status_code, 403, "启停客户字段必须仅超管可用")

        resp = self.staff.post(paths["delete"].format(fid=field["id"]))
        self.assertEqual(resp.status_code, 403, "删除客户字段必须仅超管可用")

        self.assertEqual(self._snapshot("customer"), before,
                         "越权请求不得改动任何字段定义（含新增、改名、状态、删除）")
        self.assertEqual(self._field(field["id"])["label"], PRE + "员工改不动")
        self.assertEqual(self._field(field["id"])["status"], "启用")

    # ------------------------------------- 2. 普通员工的四个合同字段写接口全 403

    def test_02_staff_contract_field_writes_are_403_and_change_nothing(self):
        field = self._mk("contract", label=PRE + "合同员工改不动")
        before = self._snapshot("contract")
        paths = WRITE_PATHS["contract"]

        self.assertEqual(self.staff.post(
            paths["create"], data=self._create_payload(PRE + "合同偷建")).status_code, 403)
        self.assertEqual(self.staff.post(
            paths["edit"].format(fid=field["id"]),
            data={"label": PRE + "合同员工改名", "field_type": "text"}).status_code, 403)
        self.assertEqual(self.staff.post(
            paths["toggle"].format(fid=field["id"])).status_code, 403)
        self.assertEqual(self.staff.post(
            paths["delete"].format(fid=field["id"])).status_code, 403)

        self.assertEqual(self._snapshot("contract"), before,
                         "越权请求不得改动任何合同字段定义")
        self.assertEqual(self._count("contract"), len(before))

    # ------------------------------------- 3. 超管四个客户字段写接口全部生效

    def test_03_super_admin_customer_field_writes_take_effect(self):
        paths = WRITE_PATHS["customer"]

        resp = self.admin.post(paths["create"],
                               data=self._create_payload(PRE + "超管新建"))
        self.assertEqual(resp.status_code, 302, "超管新建客户字段应成功并回列表页")
        with self.app.app_context():
            created = CustomField.query.filter_by(
                biz_type="customer", label=PRE + "超管新建").one()
            fid, key = created.id, created.field_key

        resp = self.admin.post(paths["edit"].format(fid=fid),
                               data={"label": PRE + "超管改名", "field_type": "text"})
        self.assertEqual(resp.status_code, 302, "超管编辑客户字段应成功")
        self.assertEqual(self._field(fid)["label"], PRE + "超管改名")
        self.assertEqual(self._field(fid)["key"], key, "改名不得改字段键")

        resp = self.admin.post(paths["toggle"].format(fid=fid))
        self.assertEqual(resp.status_code, 302, "超管启停客户字段应成功")
        self.assertEqual(self._field(fid)["status"], "停用")

        resp = self.admin.post(paths["delete"].format(fid=fid))
        self.assertEqual(resp.status_code, 302, "超管删除客户字段应成功")
        self.assertIsNone(self._field(fid))

    # ------------------------------------- 4. 合同字段：超管放行、员工挡住

    def test_04_super_admin_contract_field_writes_take_effect(self):
        paths = WRITE_PATHS["contract"]

        resp = self.admin.post(paths["create"],
                               data=self._create_payload(PRE + "合同超管新建"))
        self.assertEqual(resp.status_code, 302)
        with self.app.app_context():
            fid = CustomField.query.filter_by(
                biz_type="contract", label=PRE + "合同超管新建").one().id

        self.assertEqual(self.admin.post(
            paths["edit"].format(fid=fid),
            data={"label": PRE + "合同超管改名", "field_type": "text"}).status_code, 302)
        self.assertEqual(self._field(fid)["label"], PRE + "合同超管改名")

        self.assertEqual(self.admin.post(
            paths["toggle"].format(fid=fid)).status_code, 302)
        self.assertEqual(self._field(fid)["status"], "停用")

        self.assertEqual(self.admin.post(
            paths["delete"].format(fid=fid)).status_code, 302)
        self.assertIsNone(self._field(fid))

    # ------------------------------------- 5. 列表页：员工只读、超管有维护入口

    def test_05_list_pages_remain_readable_without_management_controls(self):
        field = self._mk("customer", label=PRE + "只读可见")

        body = self.staff.get(WRITE_PATHS["customer"]["list"]).get_data(as_text=True)
        self.assertIn(PRE + "只读可见", body, "员工仍能只读看到字段清单")
        self.assertIn("字段定义由系统管理员维护", body, "应说明维护入口只对超管开放")
        self.assertNotIn('action="/customers/fields/new"', body,
                         "非超管不得渲染新建字段表单")
        self.assertNotIn("/toggle", body, "非超管不得渲染启停入口")
        self.assertNotIn("/delete", body, "非超管不得渲染删除入口")
        self.assertNotIn(f"/customers/fields/{field['id']}/edit", body,
                         "非超管不得渲染编辑表单提交地址")

        # 超管同一页面：维护入口齐全
        admin_body = self.admin.get(WRITE_PATHS["customer"]["list"]).get_data(as_text=True)
        self.assertIn('action="/customers/fields/new"', admin_body)
        self.assertIn(f"/customers/fields/{field['id']}/toggle", admin_body)
        self.assertIn(f"/customers/fields/{field['id']}/delete", admin_body)

        # 合同字段页同样只读可进
        contract_body = self.staff.get(
            WRITE_PATHS["contract"]["list"]).get_data(as_text=True)
        self.assertIn("合同自定义字段", contract_body)
        self.assertNotIn('action="/contracts/fields/new"', contract_body)


if __name__ == "__main__":
    unittest.main()
