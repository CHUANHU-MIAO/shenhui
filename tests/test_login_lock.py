"""V1.3 section 2.5: consecutive login failures temporarily lock the account."""
import re
import sys
import unittest
import uuid
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_d11_lock")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from blueprints.auth import LOGIN_FAILURE_MESSAGE  # noqa: E402
from extensions import db  # noqa: E402
from models import OpLog, User  # noqa: E402


class LoginLockTest(unittest.TestCase):
    PASSWORD = "correct-password"

    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["LOGIN_RATE_LIMIT"] = (10_000, 1)
        with cls.app.app_context():
            init_db()

    def _user(self, label):
        username = f"lock_{label}_{uuid.uuid4().hex[:8]}"
        with self.app.app_context():
            user = User(
                username=username,
                real_name="登录锁定测试",
                must_change_password=False,
            )
            user.set_password(self.PASSWORD)
            db.session.add(user)
            db.session.commit()
            return user.id, username

    def _post(self, client, username, password):
        return client.post(
            "/login",
            data={"username": username, "password": password},
        )

    def _assert_generic_failure(self, response):
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn(LOGIN_FAILURE_MESSAGE, body)
        self.assertNotIn("锁定", body)
        self.assertNotIn("不存在", body)
        self.assertNotIn("剩余", body)

    def _flash_message(self, response):
        match = re.search(
            r'<div class="flash error">(.*?)</div>',
            response.get_data(as_text=True),
            re.S,
        )
        self.assertIsNotNone(match)
        return match.group(1)

    def test_five_failures_lock_even_correct_password_on_sixth(self):
        user_id, username = self._user("five")
        client = self.app.test_client()

        for _ in range(5):
            self._assert_generic_failure(
                self._post(client, username, "wrong-password")
            )

        with self.app.app_context():
            user = db.session.get(User, user_id)
            self.assertEqual(user.failed_login_count, 5)
            locked_until = user.locked_until
            self.assertIsNotNone(locked_until)
            self.assertGreater(locked_until, datetime.now())
            failure_logs = OpLog.query.filter_by(
                action="登录",
                object_type="用户",
                object_id=str(user_id),
                result="失败",
            ).count()
            self.assertEqual(failure_logs, 5)

        sixth = self._post(client, username, self.PASSWORD)
        self._assert_generic_failure(sixth)
        with self.app.app_context():
            user = db.session.get(User, user_id)
            self.assertEqual(user.failed_login_count, 5)
            self.assertEqual(user.locked_until, locked_until)

    def test_expired_lock_allows_correct_login(self):
        user_id, username = self._user("expired")
        client = self.app.test_client()
        for _ in range(5):
            self._post(client, username, "wrong-password")

        with self.app.app_context():
            user = db.session.get(User, user_id)
            user.locked_until = datetime.now() - timedelta(minutes=1)
            db.session.commit()

        response = self._post(client, username, self.PASSWORD)
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            user = db.session.get(User, user_id)
            self.assertEqual(user.failed_login_count, 0)
            self.assertIsNone(user.locked_until)

    def test_successful_login_resets_failure_count(self):
        user_id, username = self._user("reset")
        client = self.app.test_client()
        for _ in range(3):
            self._assert_generic_failure(
                self._post(client, username, "wrong-password")
            )
        with self.app.app_context():
            self.assertEqual(
                db.session.get(User, user_id).failed_login_count, 3
            )

        response = self._post(client, username, self.PASSWORD)
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            user = db.session.get(User, user_id)
            self.assertEqual(user.failed_login_count, 0)
            self.assertIsNone(user.locked_until)

    def test_unknown_username_five_failures_do_not_crash_or_leak(self):
        username = f"missing_{uuid.uuid4().hex[:8]}"
        client = self.app.test_client()
        for _ in range(5):
            self._assert_generic_failure(
                self._post(client, username, "wrong-password")
            )

        with self.app.app_context():
            self.assertIsNone(User.query.filter_by(username=username).first())
            failure_logs = OpLog.query.filter_by(
                action="登录",
                object_type="用户",
                object_id=username,
                result="失败",
            ).count()
            self.assertEqual(failure_logs, 5)

    def test_locked_and_normal_failure_share_same_message(self):
        locked_id, locked_username = self._user("message_locked")
        normal_id, normal_username = self._user("message_normal")
        client = self.app.test_client()

        for _ in range(5):
            self._post(client, locked_username, "wrong-password")
        locked_response = self._post(client, locked_username, self.PASSWORD)

        normal_response = self._post(client, normal_username, "wrong-password")
        self.assertEqual(
            self._flash_message(locked_response),
            self._flash_message(normal_response),
        )
        self.assertEqual(
            self._flash_message(locked_response),
            LOGIN_FAILURE_MESSAGE,
        )
        with self.app.app_context():
            self.assertEqual(
                db.session.get(User, normal_id).failed_login_count, 1
            )
            self.assertEqual(
                db.session.get(User, locked_id).failed_login_count, 5
            )


if __name__ == "__main__":
    unittest.main()
