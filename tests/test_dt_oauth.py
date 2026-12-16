"""钉钉扫码登录（配置开关式，2026-12-16 基础设施补课）。

锁以下行为：
1. 未配置 app_key/secret/回调域名 → 登录页无扫码入口、/login/dingtalk 404；
2. 配置齐全 → /login/dingtalk 302 到 login.dingtalk.com 且带 state；
3. callback：state 校验失败 → 回登录页报错；
4. callback：code 换 unionid（mock 客户端）→ external_id_map 匹配用户 → 登录成功；
5. callback：unionid 无映射/用户不可登录 → 提示联系管理员，不登录。
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_dt_oauth")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import ExternalIdMap, Setting, User  # noqa: E402


class DtOAuthBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        with cls.app.app_context():
            init_db()
            admin = User.query.filter_by(username="admin").first()
            admin.must_change_password = False
            db.session.commit()
            cls.admin_id = admin.id
            cls.role_id = admin.role_id
            cls.dept_id = admin.dept_id
        cls.client = cls.app.test_client()

    @classmethod
    def tearDownClass(cls):
        with cls.app.app_context():
            db.session.rollback()
            ExternalIdMap.query.filter_by(biz_type="employee").delete()
            for u in User.query.filter(
                    User.username.like("dt_%"),
                    User.username != "admin").all():
                db.session.delete(u)
            Setting.query.filter(
                Setting.key.like("dingtalk_%")).delete()
            db.session.commit()

    def _configure(self, on=True):
        with self.app.app_context():
            for key, val in [
                ("dingtalk_app_key", "dingtest123" if on else ""),
                ("dingtalk_app_secret", "sec" if on else ""),
                ("dingtalk_redirect_host", "crm.example.com" if on else ""),
            ]:
                row = Setting.query.filter_by(key=key).first()
                if row is None:
                    row = Setting(key=key)
                    db.session.add(row)
                row.value = val
            db.session.commit()


class TestDtOAuth(DtOAuthBase):
    def test_01_not_configured_hidden_and_404(self):
        self._configure(on=False)
        home = self.client.get("/login").get_data(as_text=True)
        self.assertNotIn("钉钉扫码登录", home, "未配置时登录页不应显示扫码入口")
        resp = self.client.get("/login/dingtalk")
        self.assertEqual(resp.status_code, 404)

    def test_02_configured_start_redirects_with_state(self):
        self._configure(on=True)
        home = self.client.get("/login").get_data(as_text=True)
        self.assertIn("钉钉扫码登录", home)
        resp = self.client.get("/login/dingtalk")
        self.assertEqual(resp.status_code, 302)
        location = resp.headers.get("Location", "")
        self.assertIn("login.dingtalk.com", location)
        self.assertIn("client_id=dingtest123", location)
        self.assertIn(
            "redirect_uri=https%3A%2F%2Fcrm.example.com%2Flogin%2Fdingtalk%2Fcallback",
            location)

    def test_03_callback_bad_state_rejected(self):
        self._configure(on=True)
        with self.client.session_transaction() as sess:
            sess["dt_oauth_state"] = "correct-state"
        resp = self.client.get(
            "/login/dingtalk/callback?code=X&state=wrong-state")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers.get("Location", ""))

    def test_04_callback_matches_unionid_logs_in(self):
        self._configure(on=True)
        with self.app.app_context():
            dt_user = User.query.filter_by(username="dt_scantest01").first()
            if dt_user is None:
                dt_user = User(
                    username="dt_scantest01", real_name="扫码员工",
                    password_hash="x", status="启用",
                    role_id=self.role_id, dept_id=self.dept_id)
                db.session.add(dt_user)
                db.session.flush()
            dt_user.must_change_password = False
            db.session.add(ExternalIdMap(
                source="dingtalk", external_id="u-union-001",
                biz_type="employee", biz_id=dt_user.id))
            db.session.commit()
            uid = dt_user.id
        with mock.patch(
            "services.dingtalk_client.exchange_code_for_unionid",
            return_value="u-union-001",
        ):
            with self.client.session_transaction() as sess:
                sess["dt_oauth_state"] = "good"
            resp = self.client.get(
                "/login/dingtalk/callback?code=X&state=good",
                follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn("工作台", body, "扫码登录成功应进入工作台")
        with self.app.app_context():
            self.assertTrue(db.session.get(User, uid) is not None)

    def test_05_callback_unknown_unionid_rejected(self):
        self._configure(on=True)
        with mock.patch(
            "services.dingtalk_client.exchange_code_for_unionid",
            return_value="u-union-unknown",
        ):
            with self.client.session_transaction() as sess:
                sess["dt_oauth_state"] = "good2"
            resp = self.client.get(
                "/login/dingtalk/callback?code=Y&state=good2",
                follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("尚未绑定", resp.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
