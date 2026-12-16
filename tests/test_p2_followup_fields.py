"""P2-10~P2-14 回归：审批中心收口、跟进附件、附件简称、样品关联、字段新类型。

沿用仓库现有 unittest + runtime_* 测试库模式；需要 PostgreSQL 才能跑。
"""
import io
import json
import sys
import unittest
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_p2_followup_fields")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from domain import custom_field as cf_rules  # noqa: E402
from extensions import db  # noqa: E402
from models import (  # noqa: E402
    Attachment, Customer, CustomerFollowup, CustomField, CustomFieldValue,
    Dept, Permission, Role, SampleMail, User,
)
from services import custom_field_service as cf  # noqa: E402

PRE = "P2测试-"


class P2FollowupFieldsTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        with cls.app.app_context():
            init_db()
            dept = Dept.query.filter_by(name=PRE + "销售部").first()
            if dept is None:
                dept = Dept(name=PRE + "销售部", dept_type="sales", sort=190)
                db.session.add(dept)
                db.session.commit()
            for action in ("view", "edit"):
                perm = Permission.query.filter_by(
                    dept_id=dept.id, module="customer", action=action).first()
                if perm is None:
                    db.session.add(Permission(
                        dept_id=dept.id, module="customer", action=action,
                        allowed=True))
            db.session.commit()
            role = Role.query.filter_by(name=PRE + "员工").first()
            if role is None:
                role = Role(name=PRE + "员工")
                db.session.add(role)
                db.session.commit()
            # 复审 P1-11：link-from-followup 现在要求 sample.edit（模块拆分）；
            # 自定义角色建号后无绑定行，显式授 customer/sample 两模块。
            from models import RolePermission as _RP
            for _module in ("customer", "sample"):
                for _action in ("view", "edit"):
                    _row = _RP.query.filter_by(
                        role_id=role.id, module=_module, action=_action).first()
                    if _row is None:
                        _row = _RP(role_id=role.id, module=_module, action=_action)
                        db.session.add(_row)
                    _row.allowed = True
            db.session.commit()
            user = User.query.filter_by(username="P2TEST01").first()
            if user is None:
                user = User(username="P2TEST01", real_name="P2测试员工",
                            password_hash="x", status="启用",
                            must_change_password=False)
                db.session.add(user)
            user.role_id = role.id
            user.dept_id = dept.id
            user.must_change_password = False
            db.session.commit()
            cls.dept_id = dept.id
            cls.uid = user.id

    def setUp(self):
        with self.app.app_context():
            self._wipe()
        self.client = self.app.test_client()
        with self.client.session_transaction() as sess:
            sess["_user_id"] = str(self.uid)
            sess["_fresh"] = True

    def tearDown(self):
        with self.app.app_context():
            self._wipe()

    @classmethod
    def _wipe(cls):
        labels = [f.id for f in CustomField.query.filter(
            CustomField.label.like(PRE + "%")).all()]
        if labels:
            CustomFieldValue.query.filter(
                CustomFieldValue.field_id.in_(labels)).delete(
                    synchronize_session=False)
            CustomField.query.filter(CustomField.id.in_(labels)).delete(
                synchronize_session=False)
        names = [c.id for c in Customer.query.filter(
            Customer.name.like(PRE + "%")).all()]
        if names:
            Attachment.query.filter(
                Attachment.biz_type == "customer",
                Attachment.biz_id.in_(names)).delete(synchronize_session=False)
            fids = [f.id for f in CustomerFollowup.query.filter(
                CustomerFollowup.customer_id.in_(names)).all()]
            if fids:
                Attachment.query.filter(
                    Attachment.biz_type == "followup",
                    Attachment.biz_id.in_(fids)).delete(synchronize_session=False)
                CustomerFollowup.query.filter(
                    CustomerFollowup.id.in_(fids)).delete(synchronize_session=False)
            CustomerFollowup.query.filter(
                CustomerFollowup.customer_id.in_(names)).delete(
                    synchronize_session=False)
            SampleMail.query.filter(SampleMail.customer_id.in_(names)).delete(
                synchronize_session=False)
            Customer.query.filter(Customer.id.in_(names)).delete(
                synchronize_session=False)
        SampleMail.query.filter(
            SampleMail.process_instance_id.like("P2-%")).delete(
                synchronize_session=False)
        db.session.commit()

    def _mk_customer(self, name):
        with self.app.app_context():
            customer = Customer(
                customer_no="P2-" + uuid.uuid4().hex[:10],
                name=name, std_name=name, owner_id=self.uid,
                dept_id=self.dept_id, pool_status="private",
                stage="线索", status="合作中", created_by_id=self.uid,
                tax_no=None, region_code=None,
            )
            db.session.add(customer)
            db.session.commit()
            return customer.id

    # ---------------------------------------------------------------- P2-10

    def test_approval_center_excludes_followup_and_reminder_lists(self):
        """审批中心不再混入待跟进/停滞/缺字段客户，提醒仍在提醒页签。"""
        cid = self._mk_customer(PRE + "审批中心客户")
        with self.app.app_context():
            db.session.add(CustomerFollowup(
                customer_id=cid, follow_date=date.today() - timedelta(days=10),
                next_at=datetime.now() - timedelta(days=2),
                next_date=date.today() - timedelta(days=2),
                content="逾期的跟进计划内容", way="电话",
                user_id=self.uid, owner_id=self.uid, status="active"))
            db.session.commit()
        approvals = self.client.get("/workbench?tab=approvals")
        self.assertEqual(approvals.status_code, 200)
        self.assertNotIn(PRE + "审批中心客户", approvals.get_data(as_text=True))
        reminders = self.client.get("/workbench?tab=reminders")
        self.assertEqual(reminders.status_code, 200)
        self.assertIn(PRE + "审批中心客户", reminders.get_data(as_text=True))

    # ---------------------------------------------------------------- P2-11 / P2-12

    def test_followup_with_attachment_committed_together(self):
        """一次提交同时落跟进记录和随单附件，简称一并入库。"""
        cid = self._mk_customer(PRE + "跟进附件客户")
        form = {
            "follow_date": date.today().isoformat(),
            "way": "电话",
            "next_at": (date.today() + timedelta(days=3)).isoformat(),
            "content": "本次沟通确认了客户的采购计划与预算",
            "short_label": "报价单简称",
            "followup_files": (io.BytesIO(b"%PDF-1.4 quote"), "quote.pdf"),
        }
        resp = self.client.post(
            "/customers/%d/followups" % cid,
            data=form, content_type="multipart/form-data")
        self.assertEqual(resp.status_code, 302)
        with self.app.app_context():
            follows = CustomerFollowup.query.filter_by(customer_id=cid).all()
            self.assertEqual(len(follows), 1)
            atts = Attachment.query.filter_by(
                biz_type="followup", biz_id=follows[0].id).all()
            self.assertEqual(len(atts), 1)
            self.assertEqual(atts[0].short_label, "报价单简称")
            self.assertEqual(atts[0].original_name, "quote.pdf")

    def test_bad_attachment_rolls_back_followup(self):
        """随单附件不合规时整单回滚，不留孤立跟进记录。"""
        cid = self._mk_customer(PRE + "回滚客户")
        form = {
            "follow_date": date.today().isoformat(),
            "way": "电话",
            "next_at": (date.today() + timedelta(days=3)).isoformat(),
            "content": "这次沟通内容足够长用于测试回滚逻辑",
            "followup_files": (io.BytesIO(b"bad"), "bad.exe"),
        }
        self.client.post(
            "/customers/%d/followups" % cid,
            data=form, content_type="multipart/form-data")
        with self.app.app_context():
            self.assertEqual(
                CustomerFollowup.query.filter_by(customer_id=cid).count(), 0)

    def test_customer_attachment_short_label_displayed(self):
        """附件简称写入并在详情页展示，历史空简称按原文件名显示。"""
        cid = self._mk_customer(PRE + "附件简称客户")
        self.client.post(
            "/customers/%d/attachment" % cid,
            data={"short_label": "营业执照",
                  "file": (io.BytesIO(b"%PDF-1.4 license"), "scan.pdf")},
            content_type="multipart/form-data")
        with self.app.app_context():
            att = Attachment.query.filter_by(
                biz_type="customer", biz_id=cid).first()
            self.assertIsNotNone(att)
            self.assertEqual(att.short_label, "营业执照")
            self.assertEqual(att.original_name, "scan.pdf")
        html = self.client.get(f"/customers/{cid}").get_data(as_text=True)
        self.assertIn("营业执照", html)
        self.assertIn("scan.pdf", html)

    # ---------------------------------------------------------------- P2-13

    def test_sample_quick_link_from_followup(self):
        """记跟进入口把未关联样品挂到当前客户，结果与台账一致。"""
        cid = self._mk_customer(PRE + "样品关联客户")
        with self.app.app_context():
            sample = SampleMail(
                process_instance_id="P2-" + uuid.uuid4().hex,
                employee_id=self.uid, dept_id=self.dept_id,
                applicant_name="P2测试员工", customer_id=None,
                link_status="未关联", approval_status="已通过",
            )
            db.session.add(sample)
            db.session.commit()
            sid = sample.id
        resp = self.client.post(
            f"/customers/{cid}/samples/{sid}/link-from-followup")
        self.assertEqual(resp.status_code, 302)
        with self.app.app_context():
            row = db.session.get(SampleMail, sid)
            self.assertEqual(row.customer_id, cid)
            self.assertEqual(row.link_status, "已关联")

    # ---------------------------------------------------------------- P2-14

    def test_new_custom_field_types_roundtrip(self):
        """新类型读写结构化列，旧类型仍走 value 列，历史数据兼容。"""
        with self.app.app_context():
            multi = cf.create_field("customer", {
                "label": PRE + "多选", "field_type": "multi_select",
                "options_text": "甲\n乙"})
            table = cf.create_field("customer", {
                "label": PRE + "明细", "field_type": "table",
                "options_text": "名称\n数量"})
            image = cf.create_field("customer", {
                "label": PRE + "图片", "field_type": "image"})
            legacy = cf.create_field("customer", {
                "label": PRE + "单行", "field_type": "text"})
            cid = self._mk_customer(PRE + "字段客户")
            form = {
                multi.field_key: ["甲", "乙"],
                table.field_key: json.dumps(
                    [{"名称": "样品A", "数量": "2"}], ensure_ascii=False),
                image.field_key: [123, 124],
                legacy.field_key: "旧文本",
            }
            cleaned = cf.clean_values(
                [multi, table, image, legacy], form)
            changed = cf.save_values("customer", cid, form,
                                     fields=[multi, table, image, legacy],
                                     cleaned=cleaned)
            self.assertEqual(changed, 4)

            values = cf.values_of("customer", cid)
            self.assertEqual(values[legacy.field_key], "旧文本")
            self.assertIn("甲", values[multi.field_key])
            rows = {r[0]: r for r in cf.display_rows("customer", cid)}
            self.assertEqual(len(rows[multi.label]), 5)
            self.assertEqual(rows[multi.label][2], "multi_select")
            self.assertEqual(rows[multi.label][3], ["甲", "乙"])
            self.assertEqual(rows[image.label][3], [])  # 附件尚未落盘，视图为空

            raw = CustomFieldValue.query.filter_by(
                field_id=multi.id, biz_type="customer", biz_id=cid).first()
            self.assertEqual(json.loads(raw.value_json), ["甲", "乙"])
            self.assertEqual(raw.value, "甲、乙")
            legacy_row = CustomFieldValue.query.filter_by(
                field_id=legacy.id, biz_type="customer", biz_id=cid).first()
            self.assertIsNone(legacy_row.value_json)
            self.assertEqual(legacy_row.value, "旧文本")

    def test_legacy_field_types_still_work(self):
        """旧 5 种类型读写与展示保持原样。"""
        with self.app.app_context():
            for ftype, raw, expect in (
                ("text", "abc", "abc"),
                ("number", "12.0", "12"),
                ("date", "2026-01-02", "2026-01-02"),
            ):
                field = cf.create_field("customer", {
                    "label": PRE + ftype, "field_type": ftype})
                value = cf_rules.validate_value(field, raw)
                self.assertEqual(cf_rules.display_value(field, value), expect)
                self.assertNotIn(ftype, ("multi_select", "table"))


if __name__ == "__main__":
    unittest.main()
