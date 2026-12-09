"""站内待办列表：本人隔离、筛选、分页上限、登录门槛与导航角标。"""
import re
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_d3_inbox")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from flask import template_rendered  # noqa: E402

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import NotificationLog, Role, User  # noqa: E402


class NotificationInboxTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        with cls.app.app_context():
            init_db()
            role = Role.query.filter_by(name="员工").first()
            role_id = role.id if role else None
            cls.user_a = cls._ensure_user("d3_inbox_a", "待办甲", role_id)
            cls.user_b = cls._ensure_user("d3_inbox_b", "待办乙", role_id)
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
             object_type="customer", object_id=None, created_at=None, minutes=0,
             read_at=None):
        with self.app.app_context():
            row = NotificationLog(
                user_id=user_id,
                channel=channel,
                event=event,
                object_type=object_type,
                object_id=object_id,
                status=status,
                created_at=created_at or (datetime.now() - timedelta(minutes=minutes)),
                read_at=read_at,
            )
            db.session.add(row)
            db.session.commit()
            return row.id

    def test_only_current_user_rows(self):
        self._add(self.a_id, "a.private", object_id="CUST-A")
        self._add(self.b_id, "b.secret", object_id="CUST-B")

        html = self.client.get("/notifications").get_data(as_text=True)

        self.assertIn("a.private", html)
        self.assertIn("CUST-A", html)
        self.assertNotIn("b.secret", html)
        self.assertNotIn("CUST-B", html)

    def test_filters_by_channel_status_and_event(self):
        self._add(self.a_id, "coowner.added", channel="inapp", status="pending",
                  object_id="C-A1")
        self._add(self.a_id, "coowner.removed", channel="email", status="sent",
                  object_id="C-A2")
        self._add(self.a_id, "recycle.candidate", channel="inapp", status="failed",
                  object_id="C-A3")

        html = self.client.get("/notifications?channel=email").get_data(as_text=True)
        self.assertIn("coowner.removed", html)
        self.assertNotIn("coowner.added", html)
        self.assertNotIn("recycle.candidate", html)

        html = self.client.get("/notifications?status=sent").get_data(as_text=True)
        self.assertIn("coowner.removed", html)
        self.assertNotIn("coowner.added", html)
        self.assertNotIn("recycle.candidate", html)

        html = self.client.get(
            "/notifications?event=recycle.candidate"
        ).get_data(as_text=True)
        self.assertIn("recycle.candidate", html)
        self.assertNotIn("coowner.added", html)
        self.assertNotIn("coowner.removed", html)

    def test_pagination_order_and_page_size_cap(self):
        base = datetime.now() - timedelta(hours=1)
        for i in range(5):
            self._add(
                self.a_id, f"page.{i}", object_id=f"P-{i}",
                created_at=base + timedelta(minutes=i),
            )

        html = self.client.get(
            "/notifications?page_size=2&page=1"
        ).get_data(as_text=True)
        self.assertIn("page.4", html)
        self.assertIn("page.3", html)
        self.assertNotIn("page.2", html)

        html = self.client.get(
            "/notifications?page_size=2&page=2"
        ).get_data(as_text=True)
        self.assertIn("page.2", html)
        self.assertIn("page.1", html)
        self.assertNotIn("page.4", html)

        # page_size 上限 100：模板上下文里的实际值必须被夹住。
        recorded = []

        def record(sender, template, context, **extra):
            recorded.append(context)

        template_rendered.connect(record, self.app)
        try:
            resp = self.client.get("/notifications?page_size=999")
        finally:
            template_rendered.disconnect(record, self.app)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(recorded[0]["page_size"], 100)
        self.assertEqual(recorded[0]["page"].per_page, 100)

    def test_login_required(self):
        anon = self.app.test_client()
        resp = anon.get("/notifications")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers.get("Location", ""))

    def test_nav_badge_counts_only_current_user_unread_inapp(self):
        self._add(self.a_id, "a.unread.1")
        self._add(self.a_id, "a.unread.2", status="sent")
        self._add(self.a_id, "a.read", read_at=datetime.now())
        self._add(self.a_id, "a.email.unread", channel="email")
        for i in range(5):
            self._add(self.b_id, f"b.unread.{i}")

        html = self.client.get("/notifications").get_data(as_text=True)

        match = re.search(
            r'<span[^>]*id="navNotificationBadge"[^>]*>([^<]+)</span>', html
        )
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1).strip(), "2")
        self.assertNotIn("b.unread", html)

    def test_unread_filter_shows_only_unread_inapp(self):
        self._add(self.a_id, "filter.unread", object_id="U-1")
        self._add(self.a_id, "filter.read", object_id="R-1",
                  read_at=datetime.now())
        self._add(self.a_id, "filter.email", object_id="E-1", channel="email")

        html = self.client.get("/notifications?unread=1").get_data(as_text=True)

        self.assertIn("filter.unread", html)
        self.assertNotIn("filter.read", html)
        self.assertNotIn("filter.email", html)

    def test_empty_state(self):
        html = self.client.get("/notifications").get_data(as_text=True)
        self.assertIn("暂无待办通知", html)


if __name__ == "__main__":
    unittest.main()
