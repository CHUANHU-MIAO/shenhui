"""Argon2id 口令哈希与旧 Werkzeug 哈希平滑迁移。"""
import sys
import unittest
import uuid
from pathlib import Path

from werkzeug.security import generate_password_hash


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402


setup_env("runtime_d5_argon2")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import User  # noqa: E402
from utils.password import hash_password, verify_password  # noqa: E402


USERNAME_PREFIX = "d5_argon2_"


class PasswordArgon2Test(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        with cls.app.app_context():
            init_db()

    @classmethod
    def tearDownClass(cls):
        with cls.app.app_context():
            User.query.filter(
                User.username.like(f"{USERNAME_PREFIX}%")
            ).delete(synchronize_session=False)
            db.session.commit()
            db.session.remove()

    def _username(self):
        return USERNAME_PREFIX + uuid.uuid4().hex

    def _add_user(self, password_hash):
        with self.app.app_context():
            user = User(
                username=self._username(),
                real_name="Argon2 测试用户",
                password_hash=password_hash,
                must_change_password=False,
            )
            db.session.add(user)
            db.session.commit()
            return user.id, user.username

    def test_hash_password_creates_argon2id(self):
        hashed = hash_password("correct horse battery staple")

        self.assertTrue(hashed.startswith("$argon2id$"))
        self.assertEqual(
            verify_password(hashed, "correct horse battery staple"),
            (True, False),
        )

    def test_set_password_uses_argon2id(self):
        user = User(username=self._username(), real_name="Argon2 测试用户")
        user.set_password("new-secret")

        self.assertTrue(user.password_hash.startswith("$argon2id$"))
        self.assertTrue(user.check_password("new-secret"))

    def test_legacy_werkzeug_hash_upgrades_in_memory_and_db(self):
        legacy_hash = generate_password_hash(
            "legacy-secret",
            method="pbkdf2:sha256",
        )
        user_id, _ = self._add_user(legacy_hash)

        with self.app.app_context():
            user = db.session.get(User, user_id)
            self.assertTrue(user.check_password("legacy-secret"))
            self.assertTrue(user.password_hash.startswith("$argon2id$"))
            db.session.commit()

            db.session.expire_all()
            stored_hash = db.session.get(User, user_id).password_hash
            self.assertTrue(stored_hash.startswith("$argon2id$"))

    def test_wrong_and_placeholder_hashes_fail_closed(self):
        hashed = hash_password("right-secret")
        self.assertEqual(verify_password(hashed, "wrong-secret"), (False, False))

        for stored_hash in (None, "", "x", "$argon2id$malformed"):
            with self.subTest(stored_hash=stored_hash):
                self.assertEqual(
                    verify_password(stored_hash, "anything"),
                    (False, False),
                )

        user_id, _ = self._add_user("x")
        with self.app.app_context():
            user = db.session.get(User, user_id)
            self.assertFalse(user.check_password("anything"))
            self.assertEqual(user.password_hash, "x")

    def test_login_http_upgrades_legacy_hash_in_database(self):
        legacy_hash = generate_password_hash(
            "login-secret",
            method="pbkdf2:sha256",
        )
        user_id, username = self._add_user(legacy_hash)
        client = self.app.test_client()

        response = client.post(
            "/login",
            data={"username": username, "password": "login-secret"},
        )

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            db.session.remove()
            stored_hash = db.session.get(User, user_id).password_hash
            self.assertTrue(stored_hash.startswith("$argon2id$"))


if __name__ == "__main__":
    unittest.main()
