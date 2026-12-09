"""通知核心：事务边界、去重、邮件重试降级与隐私正文。"""
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_d3_notify")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from jobs import notification_job as job  # noqa: E402
from models import Customer, NotificationLog, User, set_setting  # noqa: E402
from services import notification_service as notify  # noqa: E402

EVENT = "d3.notify.test"
USER_PREFIX = "d3_notify_"
CUSTOMER_PREFIX = "D3-NOTIFY-"


class NotificationDeliveryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config.update(TESTING=True)
        cls._ctx = cls.app.app_context()
        cls._ctx.push()
        init_db()

        cls.user1 = cls._user("d3_notify_user1", "通知测试甲", "d3-notify-1@example.com")
        cls.user2 = cls._user("d3_notify_user2", "通知测试乙", "d3-notify-2@example.com")
        cls.customer1 = cls._customer("D3-NOTIFY-001", "通知测试客户甲")
        cls.customer2 = cls._customer("D3-NOTIFY-002", "通知测试客户乙")
        db.session.commit()
        cls.user_ids = (cls.user1.id, cls.user2.id)
        cls.customer1_no = cls.customer1.customer_no
        cls.customer2_no = cls.customer2.customer_no
        cls.user1_email = cls.user1.email
        cls.customer1_name = cls.customer1.name

    @classmethod
    def _user(cls, username, real_name, email):
        row = User.query.filter_by(username=username).first()
        if row is None:
            row = User(
                username=username,
                real_name=real_name,
                password_hash="x",
                must_change_password=False,
            )
            db.session.add(row)
        row.real_name = real_name
        row.email = email
        row.status = "启用"
        db.session.flush()
        return row

    @classmethod
    def _customer(cls, customer_no, name):
        row = Customer.query.filter_by(customer_no=customer_no).first()
        if row is None:
            row = Customer(customer_no=customer_no, name=name, std_name=name)
            db.session.add(row)
        row.name = name
        row.std_name = name
        row.is_deleted = False
        db.session.flush()
        return row

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        cls._ctx.pop()

    def setUp(self):
        db.session.rollback()
        NotificationLog.query.filter(
            NotificationLog.user_id.in_(self.user_ids)
        ).delete(synchronize_session=False)
        # 一期默认关闭邮件；每个用例从关闭态开始，需要邮件的用例显式打开。
        set_setting(notify.EMAIL_ENABLED_SETTING, notify.EMAIL_ENABLED_DEFAULT)
        db.session.commit()

    def tearDown(self):
        db.session.rollback()

    def _enable_email(self):
        set_setting(notify.EMAIL_ENABLED_SETTING, "1")
        db.session.commit()

    def _emit(self, *, users=None, object_id=None, channels=("inapp", "email"),
              title="", body="", link="/"):
        return notify.emit(
            EVENT,
            "customer",
            object_id or self.customer1_no,
            self.user1 if users is None else users,
            title,
            body,
            link,
            channels=channels,
        )

    def _rows(self, *, object_id=None, user_id=None, channel=None):
        query = NotificationLog.query.filter_by(event=EVENT, object_type="customer")
        query = query.filter(
            NotificationLog.object_id == (object_id or self.customer1_no)
        )
        if user_id is not None:
            query = query.filter_by(user_id=user_id)
        if channel is not None:
            query = query.filter_by(channel=channel)
        return query.order_by(NotificationLog.id).all()

    def test_emit_participates_in_business_transaction(self):
        before = NotificationLog.query.filter(
            NotificationLog.user_id.in_(self.user_ids)
        ).count()

        created = self._emit(channels=("inapp",))
        self.assertEqual(len(created), 1)
        self.assertIsNotNone(created[0].id)

        db.session.rollback()
        after = NotificationLog.query.filter(
            NotificationLog.user_id.in_(self.user_ids)
        ).count()
        self.assertEqual(after, before)

    def test_default_emit_creates_inapp_only_email_disabled(self):
        """一期邮件默认关闭：默认 emit 不生成 email 行。"""
        self.assertFalse(notify.email_enabled())
        created = self._emit()

        self.assertEqual([row.channel for row in created], ["inapp"])
        inapp = self._rows(user_id=self.user1.id, channel="inapp")
        self.assertEqual(len(inapp), 1)
        self.assertEqual(self._rows(user_id=self.user1.id, channel="email"), [])
        self.assertEqual(
            inapp[0].status, "pending", "站内行本身即待办，未读前保持 pending"
        )
        self.assertIsNone(inapp[0].read_at)
        self.assertIsNone(inapp[0].sent_at)

    def test_email_copy_is_pending_delivery_when_enabled(self):
        self._enable_email()
        self._emit()

        inapp = self._rows(user_id=self.user1.id, channel="inapp")
        email = self._rows(user_id=self.user1.id, channel="email")
        self.assertEqual(len(inapp), 1)
        self.assertEqual(len(email), 1)
        self.assertEqual(inapp[0].status, "pending")
        self.assertIsNone(inapp[0].read_at)
        self.assertEqual(email[0].status, "pending")
        self.assertEqual(email[0].retry_count, 0)
        self.assertIsNone(email[0].sent_at)

    def test_job_returns_disabled_without_delivering_when_email_off(self):
        with patch.object(notify, "deliver_pending") as deliver:
            stats = job.run(limit=10)

        self.assertEqual(
            stats, {"sent": 0, "failed": 0, "degraded": 0, "disabled": True}
        )
        deliver.assert_not_called()

    def test_emit_dedupes_duplicate_users_and_repeated_calls(self):
        self._enable_email()
        max_id = db.session.query(db.func.max(User.id)).scalar() or 0
        invalid_id = max_id + 1_000_000
        users = [self.user1, self.user1.id, self.user1, None, invalid_id, object()]

        first = self._emit(users=users)
        second = self._emit(users=[self.user1.id, None, invalid_id])

        self.assertEqual(len(first), 2)
        self.assertEqual(second, [])
        self.assertEqual(
            [row.channel for row in self._rows(user_id=self.user1.id)],
            ["inapp", "email"],
        )

    def test_same_event_next_day_emits_again(self):
        """去重窗口是自然日：昨天的同事件不压掉今天的新通知（D108）。"""
        self._enable_email()
        first = self._emit()
        self.assertEqual(len(first), 2)
        for row in self._rows(user_id=self.user1.id):
            row.created_at = datetime.now() - timedelta(days=1)
        db.session.commit()

        second = self._emit()
        self.assertEqual(len(second), 2, "跨日应重新生成站内 + 邮件两条")
        self.assertEqual(len(self._rows(user_id=self.user1.id)), 4)

    def test_dedupe_does_not_mix_customers_or_recipients(self):
        self._enable_email()
        self._emit(users=self.user1, object_id=self.customer1_no)
        self._emit(users=self.user1, object_id=self.customer2_no)
        self._emit(users=self.user2, object_id=self.customer1_no)

        for user_id, object_id in (
            (self.user1.id, self.customer1_no),
            (self.user1.id, self.customer2_no),
            (self.user2.id, self.customer1_no),
        ):
            with self.subTest(user_id=user_id, object_id=object_id):
                rows = self._rows(object_id=object_id, user_id=user_id)
                self.assertEqual(
                    sorted(row.channel for row in rows),
                    ["email", "inapp"],
                )

    def test_deliver_pending_marks_success_and_omits_sensitive_content(self):
        self._enable_email()
        self._emit(
            channels=("email",),
            title="电话 13800138000",
            body="合同金额 10000",
        )

        with patch.object(notify, "send_mail", return_value=(True, "ok")) as send:
            stats = notify.deliver_pending(limit=10)

        self.assertEqual(stats, {"sent": 1, "failed": 0, "degraded": 0})
        send.assert_called_once()
        _subject, body, recipient = send.call_args.args
        self.assertEqual(recipient, self.user1_email)
        self.assertIn(notify._event_label(EVENT), body)
        self.assertIn(self.customer1_name, body)
        self.assertNotIn("13800138000", body)
        self.assertNotIn("10000", body)

        email = self._rows(user_id=self.user1.id, channel="email")[0]
        self.assertEqual(email.status, "sent")
        self.assertIsNotNone(email.sent_at)
        self.assertIsNone(email.error_message)

    def test_third_failure_degrades_and_stops_retrying(self):
        self.assertEqual(notify.MAX_EMAIL_RETRY, 3)
        self._enable_email()
        self._emit(channels=("email",))

        with patch.object(
            notify, "send_mail", return_value=(False, "未配置 SMTP 或收件人")
        ) as send:
            for attempt in (1, 2):
                stats = notify.deliver_pending(limit=10)
                self.assertEqual(
                    stats, {"sent": 0, "failed": 1, "degraded": 0}
                )
                email = self._rows(user_id=self.user1.id, channel="email")[0]
                self.assertEqual(email.status, "pending")
                self.assertEqual(email.retry_count, attempt)
                self.assertEqual(email.error_message, "未配置 SMTP 或收件人")

            third = notify.deliver_pending(limit=10)
            self.assertEqual(
                third, {"sent": 0, "failed": 1, "degraded": 1}
            )
            email = self._rows(user_id=self.user1.id, channel="email")[0]
            self.assertEqual(email.status, "failed")
            self.assertEqual(email.retry_count, 3)
            self.assertEqual(email.error_message, "未配置 SMTP 或收件人")

            fourth = notify.deliver_pending(limit=10)
            self.assertEqual(fourth, {"sent": 0, "failed": 0, "degraded": 0})
            self.assertEqual(send.call_count, 3)

    def test_build_email_body_has_only_safe_business_fields(self):
        body = notify.build_email_body(
            "客户回收候选待复核",
            "通知测试客户甲",
            "/customers/1",
        )

        self.assertIn("事项：客户回收候选待复核", body)
        self.assertIn("客户：通知测试客户甲", body)
        self.assertIn("站内链接：/customers/1", body)
        self.assertNotIn("13800138000", body)
        self.assertNotIn("10000", body)


if __name__ == "__main__":
    unittest.main()
