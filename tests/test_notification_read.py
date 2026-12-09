"""通知已读状态：本人隔离、仅站内、全部已读、角标与幂等。"""
import re
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_d5_read")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import NotificationLog, Role, User  # noqa: E402


class NotificationReadTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        with cls.app.app_context():
            init_db()
            role = Role.query.filter_by(name="员工").first()
            role_id = role.id if role else None
            cls.user_a = cls._ensure_user("d5_read_a", "已读甲", role_id)
            cls.user_b = cls._ensure_user("d5_read_b", "已读乙", role_id)
            cls.a_id = cls.user_a.id
            cls.b_id = cls.user_b.id
        cls.client = cls.app.test_client()

    @classmethod
    def _ensure_user(cls, username, real_name, role_id):
        user = User.query.filter_by(username=username).first()
        if user is None:
            user = User(username=username, real_name=real_name, role_id=role_id)
            user.set_password("test-only")
            db.session.add(user)
        user.status = "启用"
        user.must_change_password = False
        db.session.commit()
        return user

    def setUp(self):
        with self.app.app_context():
            NotificationLog.query.filter(
                NotificationLog.user_id.in_((self.a_id, self.b_id))
            ).delete(synchronize_session=False)
            db.session.commit()
        self._login(self.a_id)

    def _login(self, user_id):
        with self.client.session_transaction() as sess:
            sess["_user_id"] = str(user_id)
            sess["_fresh"] = True

    def _add(self, user_id, event, *, channel="inapp", status="pending",
             object_type="customer", object_id=None, read_at=None):
        with self.app.app_context():
            row = NotificationLog(
                user_id=user_id,
                channel=channel,
                event=event,
                object_type=object_type,
                object_id=object_id,
                status=status,
                read_at=read_at,
            )
            db.session.add(row)
            db.session.commit()
            return row.id

    def _row(self, nid):
        with self.app.app_context():
            return db.session.get(NotificationLog, nid)

    def test_mark_read_sets_read_at_for_current_user(self):
        nid = self._add(self.a_id, "read.mark.one")

        resp = self.client.post(f"/notifications/{nid}/read")

        self.assertEqual(resp.status_code, 302)
        self.assertIsNotNone(self._row(nid).read_at)

    def test_cannot_mark_another_users_notification(self):
        nid = self._add(self.b_id, "read.other.secret")

        resp = self.client.post(f"/notifications/{nid}/read")

        self.assertEqual(resp.status_code, 404)
        self.assertIsNone(self._row(nid).read_at)

    def test_cannot_mark_email_copy_as_read(self):
        nid = self._add(self.a_id, "read.email.copy", channel="email")

        resp = self.client.post(f"/notifications/{nid}/read")

        self.assertEqual(resp.status_code, 404)
        self.assertIsNone(self._row(nid).read_at)

    def test_read_all_marks_only_own_unread_inapp(self):
        old = datetime.now() - timedelta(days=3)
        unread_id = self._add(self.a_id, "read.all.unread")
        already_id = self._add(self.a_id, "read.all.already", read_at=old)
        email_id = self._add(self.a_id, "read.all.email", channel="email")
        other_id = self._add(self.b_id, "read.all.other")

        resp = self.client.post("/notifications/read-all")

        self.assertEqual(resp.status_code, 302)
        self.assertIsNotNone(self._row(unread_id).read_at)
        self.assertEqual(self._row(already_id).read_at, old)
        self.assertIsNone(self._row(email_id).read_at)
        self.assertIsNone(self._row(other_id).read_at)

    def test_badge_counts_only_unread_inapp(self):
        self._add(self.a_id, "badge.unread.pending")
        self._add(self.a_id, "badge.unread.sent", status="sent")
        self._add(self.a_id, "badge.read", read_at=datetime.now())
        self._add(self.a_id, "badge.email", channel="email")
        self._add(self.b_id, "badge.other")

        html = self.client.get("/notifications").get_data(as_text=True)
        match = re.search(
            r'<span[^>]*id="navNotificationBadge"[^>]*>([^<]+)</span>', html
        )

        self.assertIsNotNone(match)
        self.assertEqual(match.group(1).strip(), "2")

    def test_repeated_mark_read_is_idempotent(self):
        nid = self._add(self.a_id, "read.idempotent")

        first = self.client.post(f"/notifications/{nid}/read")
        first_read_at = self._row(nid).read_at
        second = self.client.post(f"/notifications/{nid}/read")
        second_read_at = self._row(nid).read_at

        self.assertEqual(first.status_code, 302)
        self.assertEqual(second.status_code, 302)
        self.assertIsNotNone(first_read_at)
        self.assertEqual(second_read_at, first_read_at)

    def test_unread_filter_hides_read_and_email_rows(self):
        self._add(self.a_id, "read.filter.unread", object_id="F-U")
        self._add(self.a_id, "read.filter.read", object_id="F-R",
                  read_at=datetime.now())
        self._add(self.a_id, "read.filter.email", object_id="F-E",
                  channel="email")

        html = self.client.get("/notifications?unread=1").get_data(as_text=True)

        self.assertIn("read.filter.unread", html)
        self.assertNotIn("read.filter.read", html)
        self.assertNotIn("read.filter.email", html)


if __name__ == "__main__":
    unittest.main()
