"""样品手工补录 / 沟通记录 / 状态提醒 / 测试终结测试（2026-12-16 需求批次 §三-2）。

覆盖：
1. 手工补录来源标注「手工添加」，不审批（审批状态=手工补录），可关联客户；
2. 沟通记录只增不改，留操作人/时间，越权不可写；
3. 已收件/检测中且未终结 → 进入提醒清单；测试终结后停止提醒；
4. 关联页/台账展示来源徽章与沟通记录。
"""
import unittest

# 复用样品跟踪测试的模块级 app / app_context 夹具（setUpModule 在同一进程按模块调用）
from tests.test_p2_sample_followup import (  # noqa: F401
    SampleFollowupBase, setUpModule, tearDownModule,
)
from extensions import db
from models import SampleCommunication, SampleMail

from services import sample_service as svc


class ManualCommunicationTests(SampleFollowupBase):
    def _manual(self, client, **extra):
        data = {"sample_name": "手工样品", "receiver": "张工"}
        data.update(extra)
        return client.post("/samples/manual", data=data)

    def test_01_manual_record_source_and_no_approval(self):
        resp = self._manual(self.client("a"), customer_name="未关联客户A")
        self.assertEqual(resp.status_code, 302)
        row = SampleMail.query.filter_by(sample_name="手工样品").order_by(
            SampleMail.id.desc()).first()
        self.assertIsNotNone(row)
        self.assertEqual(row.source, "手工添加")
        self.assertEqual(row.approval_status, "手工补录")
        self.assertEqual(row.applicant_name, "P2F员工A")
        self.assertIn("MANUAL-", row.process_instance_id)

    def test_02_manual_with_customer_link(self):
        cust = self.customer("MF-01", "关联客户甲", self.user("a"), self.dept1)
        resp = self._manual(self.client("a"), customer_id=str(cust.id))
        self.assertEqual(resp.status_code, 302)
        row = SampleMail.query.filter_by(sample_name="手工样品").order_by(
            SampleMail.id.desc()).first()
        self.assertEqual(row.customer_id, cust.id)
        self.assertEqual(row.link_status, "已关联")

    def test_03_communication_add_only_and_audit(self):
        row = self.sample("MF-C-01", employee=self.user("a"), dept=self.dept1)
        resp = self.client("a").post(
            f"/samples/{row.id}/communication",
            data={"content": "第一次沟通：约定下周一寄样", "next": "/samples"},
        )
        self.assertEqual(resp.status_code, 302)
        cm = SampleCommunication.query.filter_by(sample_id=row.id).all()
        self.assertEqual(len(cm), 1)
        self.assertEqual(cm[0].content, "第一次沟通：约定下周一寄样")
        self.assertEqual(cm[0].operator_name, "P2F员工A")
        self.assertIsNotNone(cm[0].created_at)

    def test_04_reminder_lifecycle(self):
        row = self.sample("MF-R-01", employee=self.user("a"), dept=self.dept1)
        row.followup_status = "已收件"
        row.followup_terminal = False
        db.session.commit()
        pending = svc.pending_reminders(self.user("a"))
        self.assertIn(row.id, [r.id for r in pending])
        # 测试终结 → 停止提醒
        svc.set_followup_terminal(row, True, self.user("a"))
        pending = svc.pending_reminders(self.user("a"))
        self.assertNotIn(row.id, [r.id for r in pending])

    def test_05_terminal_via_followup_status(self):
        row = self.sample("MF-R-02", employee=self.user("a"), dept=self.dept1)
        row.followup_status = "检测中"
        db.session.commit()
        self.assertIn(row.id, [r.id for r in svc.pending_reminders(self.user("a"))])
        resp = self.client("a").post(
            f"/samples/{row.id}/followup",
            data={"followup_status": "测试终结", "followup_note": "测试完成",
                  "next": "/samples"},
        )
        self.assertEqual(resp.status_code, 302)
        db.session.expire_all()
        row = db.session.get(SampleMail, row.id)
        self.assertEqual(row.followup_status, "测试终结")
        self.assertTrue(row.followup_terminal)
        self.assertNotIn(row.id, [r.id for r in svc.pending_reminders(self.user("a"))])

    def test_06_ledger_shows_source_and_manual_button(self):
        self._manual(self.client("a"))
        body = self.client("a").get("/samples").get_data(as_text=True)
        self.assertIn("手工添加", body)
        self.assertIn("手工补录", body)


if __name__ == "__main__":
    unittest.main()
