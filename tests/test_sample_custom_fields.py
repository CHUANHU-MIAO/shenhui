"""样品快递自定义字段回归（2026-12-18）。

覆盖：
1. 字段管理新增「样品快递」页签；普通有模块编辑权的员工可只读，但写定义 403；
2. 内置字段名被拦截；
3. 手工补录可填写自定义字段，必填校验服务端生效，台账追加列显示；
4. 单条记录扩展字段编辑、数据范围（别人看不到也改不了）；
5. 钉钉同步按「自定义字段名称 = 钉钉组件名称」单向写入基础类型；
   同名组件更新时覆盖，非同步类型/钉钉没有的字段保留手工值；
6. 图片/附件字段在本机上传与按范围下载。

独立库 runtime_sample_custom_fields。
"""
import io
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_sample_custom_fields")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import (Attachment, CustomField, CustomFieldValue, Dept,  # noqa: E402
                    ExternalIdMap, OpLog, Role, RolePermission, SampleExpressItem,
                    SampleMail, User)
from sqlalchemy import or_  # noqa: E402
from services import custom_field_service as cf  # noqa: E402
from services import dingtalk_sync_service as sync_svc  # noqa: E402

DEPT = "SFC自定义字段测试部"
U_STAFF_A = "sfc_staff_a"
U_STAFF_B = "sfc_staff_b"
PRE = "SFC-"
PROC = "SFC-PROC"

_APP = None
_CTX = None
_IDS = {}


def _ensure_role(name):
    role = Role.query.filter_by(name=name).first()
    if role is None:
        role = Role(name=name)
        db.session.add(role)
        db.session.commit()
    return role


def _ensure_user(username, real_name, dept, role):
    user = User.query.filter_by(username=username).first()
    if user is None:
        user = User(username=username, real_name=real_name, dept_id=dept.id,
                    role_id=role.id, password_hash="x", status="启用",
                    must_change_password=False)
        db.session.add(user)
    user.real_name = real_name
    user.dept_id = dept.id
    user.role_id = role.id
    user.status = "启用"
    user.must_change_password = False
    db.session.commit()
    return user


def setUpModule():
    global _APP, _CTX
    _APP = create_app()
    _APP.config["WTF_CSRF_ENABLED"] = False
    _APP.config["TESTING"] = True
    _CTX = _APP.app_context()
    _CTX.push()
    try:
        init_db()
        dept = Dept.query.filter_by(name=DEPT).first()
        if dept is None:
            dept = Dept(name=DEPT, dept_type="sales", sort=88)
            db.session.add(dept)
            db.session.commit()
        role = _ensure_role("员工")
        for action in ("view", "edit"):
            row = RolePermission.query.filter_by(
                role_id=role.id, module="sample", action=action).first()
            if row is None:
                row = RolePermission(role_id=role.id, module="sample", action=action)
                db.session.add(row)
            row.allowed = True
            row2 = RolePermission.query.filter_by(
                role_id=role.id, module="assistant", action=action).first()
            if row2 is None:
                row2 = RolePermission(role_id=role.id, module="assistant", action=action)
                db.session.add(row2)
            row2.allowed = action == "view"
        db.session.commit()
        staff_a = _ensure_user(U_STAFF_A, "SFC员工甲", dept, role)
        staff_b = _ensure_user(U_STAFF_B, "SFC员工乙", dept, role)
        admin = User.query.filter_by(username="admin").first()
        admin.must_change_password = False
        db.session.commit()
        _IDS.update(admin=admin.id, staff_a=staff_a.id, staff_b=staff_b.id,
                    dept=dept.id, role=role.id)
        _wipe()
    except Exception:
        db.session.remove()
        _CTX.pop()
        raise


def tearDownModule():
    db.session.remove()
    _CTX.pop()


def _wipe():
    field_ids = [f.id for f in CustomField.query.filter(
        CustomField.biz_type == "sample",
        CustomField.label.like(PRE + "%")).all()]
    if field_ids:
        CustomFieldValue.query.filter(
            CustomFieldValue.field_id.in_(field_ids)).delete(synchronize_session=False)
        CustomField.query.filter(CustomField.id.in_(field_ids)).delete(
            synchronize_session=False)
    sample_ids = [s.id for s in SampleMail.query.filter(or_(
        SampleMail.process_instance_id.like(PRE + "%"),
        SampleMail.sample_name.like(PRE + "%"))).all()]
    if sample_ids:
        CustomFieldValue.query.filter(
            CustomFieldValue.biz_type == "sample",
            CustomFieldValue.biz_id.in_(sample_ids)).delete(synchronize_session=False)
        Attachment.query.filter(
            Attachment.biz_type == "sample",
            Attachment.biz_id.in_(sample_ids)).delete(synchronize_session=False)
        SampleExpressItem.query.filter(
            SampleExpressItem.express_id.in_(sample_ids)).delete(synchronize_session=False)
        SampleMail.query.filter(SampleMail.id.in_(sample_ids)).delete(
            synchronize_session=False)
    ExternalIdMap.query.filter_by(source="dingtalk", biz_type="sample_mail").delete(
        synchronize_session=False)
    OpLog.query.filter(OpLog.object_type == "样品快递").delete(synchronize_session=False)
    db.session.commit()


class SampleCustomFieldTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _APP

    def setUp(self):
        db.session.rollback()
        _wipe()

    def client(self, key):
        from flask import g
        g.pop("_login_user", None)
        c = self.app.test_client()
        with c.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(_IDS[key])
            sess["_fresh"] = True
        return c

    def _mk(self, **kwargs):
        payload = {"label": PRE + "字段", "field_type": "text"}
        payload.update(kwargs)
        field = cf.create_field("sample", payload)
        return {"id": field.id, "key": field.field_key, "label": field.label}

    def _sample(self, instance_id=None, employee_key="staff_a"):
        user = db.session.get(User, _IDS[employee_key])
        row = SampleMail(
            process_instance_id=instance_id or (PRE + "SAMPLE"),
            employee_id=user.id, dept_id=user.dept_id,
            applicant_name=user.real_name, sample_name="样品A",
            source="钉钉同步", approval_status="已通过",
            status="待确认", link_status="未关联", started_at=datetime.now(),
        )
        db.session.add(row)
        db.session.commit()
        return row

    # ------------------------------------------------------------ 字段管理入口
    def test_01_field_management_tab_and_authz(self):
        admin = self.client("admin")
        resp = admin.get("/samples/fields")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("样品快递", html)
        self.assertIn("钉钉同步", html)

        resp = admin.post("/samples/fields/new", data={
            "label": PRE + "样品用途", "field_type": "select",
            "options_text": "研发\n质检", "show_in_list": "1",
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        field = CustomField.query.filter_by(
            biz_type="sample", label=PRE + "样品用途").first()
        self.assertIsNotNone(field)
        self.assertEqual(field.field_type, "select")
        self.assertTrue(field.show_in_list)
        self.assertIn("同名同步", resp.get_data(as_text=True))

        # 普通员工有 sample.edit 也仅能只读查看，维护定义 403
        staff = self.client("staff_a")
        self.assertEqual(staff.get("/samples/fields").status_code, 200)
        before = CustomField.query.filter_by(biz_type="sample").count()
        resp = staff.post("/samples/fields/new", data={
            "label": PRE + "越权字段", "field_type": "text"})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(CustomField.query.filter_by(biz_type="sample").count(), before)

    def test_02_reserved_label_blocked(self):
        with self.assertRaises(cf.FieldError):
            cf.create_field("sample", {"label": "样品名称", "field_type": "text"})
        with self.assertRaises(cf.FieldError):
            cf.create_field("sample", {"label": "快递单号", "field_type": "text"})
        self.assertIsNone(CustomField.query.filter_by(
            biz_type="sample", label="样品名称").first())

    # ------------------------------------------------------------ 手工补录与台账
    def test_03_manual_entry_saves_and_lists_custom_fields(self):
        f_use = self._mk(label=PRE + "样品用途", field_type="select",
                         options_text="研发\n质检", show_in_list="1")
        f_note = self._mk(label=PRE + "补充说明", field_type="textarea")
        admin = self.client("admin")
        resp = admin.post("/samples/manual", data={
            "sample_name": PRE + "手工样品", "customer_name": PRE + "手工客户",
            "followup_status": "未处理", f_use["key"]: "研发",
            f_note["key"]: "加急寄送，低温保存",
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        row = SampleMail.query.filter_by(sample_name=PRE + "手工样品").first()
        self.assertIsNotNone(row)
        self.assertEqual(row.source, "手工添加")
        values = cf.values_of("sample", row.id)
        self.assertEqual(values[f_use["key"]], "研发")
        self.assertEqual(values[f_note["key"]], "加急寄送，低温保存")

        listing = admin.get("/samples?q=" + PRE + "手工样品").get_data(as_text=True)
        self.assertIn(PRE + "样品用途", listing)   # 列表表头
        self.assertIn("研发", listing)              # 列表值

        page = admin.get(f"/samples/{row.id}/fields").get_data(as_text=True)
        self.assertIn("研发", page)
        self.assertIn("加急寄送，低温保存", page)

    def test_04_required_custom_field_enforced_on_manual(self):
        f_req = self._mk(label=PRE + "必填项", field_type="text", required="1")
        admin = self.client("admin")
        resp = admin.post("/samples/manual", data={
            "sample_name": PRE + "缺必填样品", "followup_status": "未处理",
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("为必填", resp.get_data(as_text=True))
        self.assertIsNone(SampleMail.query.filter_by(
            sample_name=PRE + "缺必填样品").first())
        resp = admin.post("/samples/manual", data={
            "sample_name": PRE + "齐备样品", "followup_status": "未处理",
            f_req["key"]: "已填",
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        row = SampleMail.query.filter_by(sample_name=PRE + "齐备样品").first()
        self.assertIsNotNone(row)
        self.assertEqual(cf.values_of("sample", row.id)[f_req["key"]], "已填")

    # ------------------------------------------------------------ 单条编辑与数据范围
    def test_05_edit_custom_fields_and_scope(self):
        f_use = self._mk(label=PRE + "样品用途", field_type="text")
        row = self._sample(PRE + "SCOPE-1")
        a = self.client("staff_a")
        resp = a.post(f"/samples/{row.id}/fields", data={
            f_use["key"]: "稳定性研究", "next": "/samples",
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(cf.values_of("sample", row.id)[f_use["key"]], "稳定性研究")
        self.assertTrue(OpLog.query.filter_by(
            object_type="样品快递", action="更新样品自定义字段").first() is not None)

        # 员工乙看不到甲名下未关联样品：查看/保存都 404，且值不被改
        b = self.client("staff_b")
        self.assertEqual(b.get(f"/samples/{row.id}/fields").status_code, 404)
        resp = b.post(f"/samples/{row.id}/fields", data={
            f_use["key"]: "越权修改"})
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(cf.values_of("sample", row.id)[f_use["key"]], "稳定性研究")

    # ------------------------------------------------------------ 钉钉同名单向同步
    def _detail(self, updated, text_value="稳定性研究", select_value="加急",
                multi=None, with_table=False, with_manual_component=False):
        comps = [
            {"name": "客户名称", "value": PRE + "钉钉客户"},
            {"name": "申请人", "value": "SFC员工甲"},
            {"name": "寄样明细", "value": [
                {"样品名称": "样品A", "数量": "2", "单位": "瓶"}]},
            {"name": "收件人", "value": "张三"},
            {"name": "联系电话", "value": "13800001111"},
            {"name": "收件地址", "value": "河北省邯郸市测试路1号"},
            {"name": "快递单号", "value": "SF-SFC-1"},
            {"name": "承运商", "value": "顺丰"},
            {"name": PRE + "样品用途", "value": text_value},
            {"name": PRE + "加急等级", "value": select_value},
            {"name": PRE + "预计日期", "value": "2026-12-25"},
            {"name": PRE + "测试标签", "value": multi if multi is not None else ["低温", "避光"]},
        ]
        if with_table:
            comps.append({"name": PRE + "检测明细", "value": [{"项目": "含量"}]})
        if with_manual_component:
            comps.append({"name": PRE + "手工字段", "value": "来自钉钉"})
        created = datetime(2026, 12, 18, 9, 0, 0)
        return {
            "title": "样品快递申请", "status": "COMPLETED",
            "originatorUserId": "sfc-no-such-employee",
            "createTime": int(created.timestamp() * 1000),
            "updateTime": int(updated.timestamp() * 1000),
            "finishTime": int(updated.timestamp() * 1000),
            "form_component_values": comps,
        }

    def test_06_dingtalk_same_name_sync(self):
        f_text = self._mk(label=PRE + "样品用途", field_type="text", show_in_list="1")
        f_select = self._mk(label=PRE + "加急等级", field_type="select",
                            options_text="普通\n加急")
        f_date = self._mk(label=PRE + "预计日期", field_type="date")
        f_multi = self._mk(label=PRE + "测试标签", field_type="multi_select",
                           options_text="低温\n避光\n无菌")
        f_table = self._mk(label=PRE + "检测明细", field_type="table",
                           options_text="项目\n结果")
        f_manual = self._mk(label=PRE + "手工字段", field_type="text")

        updated = datetime(2026, 12, 18, 10, 0, 0)
        outcome = sync_svc._save_sample_mail(
            PRE + "DT-1", self._detail(updated, with_table=True), process_code=PROC)
        self.assertEqual(outcome, "inserted")
        db.session.commit()
        row = SampleMail.query.filter_by(process_instance_id=PRE + "DT-1").first()
        self.assertIsNotNone(row)
        values = cf.values_of("sample", row.id)
        self.assertEqual(values[f_text["key"]], "稳定性研究")
        self.assertEqual(values[f_select["key"]], "加急")
        self.assertEqual(values[f_date["key"]], "2026-12-25")
        self.assertEqual(values[f_multi["key"]], "低温、避光")
        # 明细/表格不是基础同步类型：即使钉钉有同名组件也不写入
        self.assertNotIn(f_table["key"], values)

        # 手工维护表格与钉钉没有的字段
        cf.save_values("sample", row.id,
                       fields=[db.session.get(CustomField, f_table["id"]),
                               db.session.get(CustomField, f_manual["id"])], cleaned={
            f_table["key"]: '[{"项目":"含量","结果":"99%"}]',
            f_manual["key"]: "本地手工值",
        })
        db.session.commit()
        self.assertEqual(cf.values_of("sample", row.id)[f_manual["key"]], "本地手工值")

        # 下一次同步：同名基础字段更新；未出现在新表单里的字段保持原值
        updated2 = updated + timedelta(hours=1)
        outcome = sync_svc._save_sample_mail(
            PRE + "DT-1",
            self._detail(updated2, text_value="新用途", select_value="普通",
                         multi=["无菌"], with_table=False),
            process_code=PROC)
        self.assertEqual(outcome, "updated")
        db.session.commit()
        values = cf.values_of("sample", row.id)
        self.assertEqual(values[f_text["key"]], "新用途")
        self.assertEqual(values[f_select["key"]], "普通")
        self.assertEqual(values[f_multi["key"]], "无菌")
        self.assertIn(f_table["key"], values)
        self.assertEqual(values[f_manual["key"]], "本地手工值")

    # ------------------------------------------------------------ 图片/附件字段
    def test_07_attachment_upload_download_and_scope(self):
        f_att = self._mk(label=PRE + "寄样照片", field_type="attachment")
        row = self._sample(PRE + "ATT-1")
        a = self.client("staff_a")
        resp = a.post(
            f"/attachment/custom-field/sample/{row.id}/{f_att['key']}",
            data={"file": (io.BytesIO(b"hello sample attachment"), "SFC-report.txt"),
                  "short_label": "检测报告", "next": f"/samples/{row.id}/fields"},
            content_type="multipart/form-data", follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("检测报告", resp.get_data(as_text=True))
        values = cf.values_of("sample", row.id)
        self.assertEqual(values.get(f_att["key"]), "检测报告")
        att = Attachment.query.filter_by(
            biz_type="sample", biz_id=row.id, status="active").first()
        self.assertIsNotNone(att)
        dl = a.get(f"/attachment/{att.id}/download")
        self.assertEqual(dl.status_code, 200)
        dl.close()

        b = self.client("staff_b")
        self.assertEqual(b.get(f"/attachment/{att.id}/download").status_code, 404)
        # 普通员工乙无权给甲的记录上传
        resp = b.post(
            f"/attachment/custom-field/sample/{row.id}/{f_att['key']}",
            data={"file": (io.BytesIO(b"x"), "x.txt")},
            content_type="multipart/form-data")
        self.assertEqual(resp.status_code, 404)

    def test_08_new_field_backfills_existing_synced_samples(self):
        updated = datetime(2026, 12, 18, 11, 0, 0)
        outcome = sync_svc._save_sample_mail(
            PRE + "DT-BACKFILL", self._detail(updated), process_code=PROC)
        self.assertEqual(outcome, "inserted")
        db.session.commit()
        row = SampleMail.query.filter_by(
            process_instance_id=PRE + "DT-BACKFILL").first()
        self.assertIsNotNone(row.raw_form)

        # 字段是同步后才新建的：创建时从 raw_form 回填已有审批数据
        field = self._mk(label=PRE + "样品用途", field_type="text")
        values = cf.values_of("sample", row.id)
        self.assertEqual(values.get(field["key"]), "稳定性研究")


if __name__ == "__main__":
    unittest.main(verbosity=2)
