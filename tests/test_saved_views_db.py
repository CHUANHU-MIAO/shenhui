"""数据库持久化的客户列表保存筛选。"""
import json
import re
import sys
import unittest
from html import unescape
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_d9_views")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import CustomerSavedView, Dept, Permission, Role, User  # noqa: E402


SAVED_VIEW_KEYS = {
    "scope", "q", "type", "stage", "dept_id", "region", "region_code",
    "owner_id", "updated_after", "stale_min", "market", "product_category",
}


class SavedViewsDatabaseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        with cls.app.app_context():
            init_db()
            role = Role.query.filter_by(name="员工").first()
            if role is None:
                role = Role(name="员工")
                db.session.add(role)
                db.session.flush()
            dept = Dept.query.filter_by(name="D9筛选部").first()
            if dept is None:
                dept = Dept(name="D9筛选部", dept_type="sales", sort=910)
                db.session.add(dept)
                db.session.flush()
            permission = Permission.query.filter_by(
                dept_id=dept.id, module="customer", action="view"
            ).first()
            if permission is None:
                db.session.add(Permission(
                    dept_id=dept.id, module="customer", action="view",
                    allowed=True,
                ))

            def make_user(username, real_name):
                user = User.query.filter_by(username=username).first()
                if user is None:
                    user = User(username=username, password_hash="x")
                    db.session.add(user)
                user.real_name = real_name
                user.role_id = role.id
                user.dept_id = dept.id
                user.status = "启用"
                user.must_change_password = False
                return user

            cls.user_a = make_user("d9_views_user_a", "D9筛选用户甲")
            cls.user_b = make_user("d9_views_user_b", "D9筛选用户乙")
            db.session.commit()
            cls.user_a_id = cls.user_a.id
            cls.user_b_id = cls.user_b.id

    def setUp(self):
        with self.app.app_context():
            CustomerSavedView.query.filter(
                CustomerSavedView.user_id.in_(
                    [self.user_a_id, self.user_b_id]
                )
            ).delete(synchronize_session=False)
            db.session.commit()

    def _client(self, user_id):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(user_id)
            sess["_fresh"] = True
        return client

    def _save(self, client, name, **filters):
        payload = {"name": name, "scope": "my"}
        payload.update(filters)
        return client.post("/customers/saved-views", data=payload)

    def _rows(self, user_id):
        with self.app.app_context():
            return CustomerSavedView.query.filter_by(
                user_id=user_id
            ).order_by(CustomerSavedView.id).all()

    def test_01_save_filters_illegal_keys_and_same_name_overwrite(self):
        client = self._client(self.user_a_id)
        response = self._save(
            client, "重点企业",
            q="北京", type="企业", stage="意向", dept_id="12",
            region="北京市", region_code="110000", illegal_key="drop-me",
        )
        self.assertEqual(response.status_code, 302)

        rows = self._rows(self.user_a_id)
        self.assertEqual(len(rows), 1)
        params = json.loads(rows[0].params)
        self.assertEqual(set(params), SAVED_VIEW_KEYS)
        self.assertNotIn("illegal_key", params)
        self.assertEqual(params["q"], "北京")
        self.assertEqual(params["region_code"], "110000")

        response = self._save(client, "重点企业", q="上海", stage="成交")
        self.assertEqual(response.status_code, 302)
        rows = self._rows(self.user_a_id)
        self.assertEqual(len(rows), 1, "同名保存必须覆盖而不是新增")
        params = json.loads(rows[0].params)
        self.assertEqual(params["q"], "上海")
        self.assertEqual(params["stage"], "成交")

    def test_02_limit_is_twenty_per_user(self):
        client = self._client(self.user_a_id)
        for index in range(20):
            response = self._save(client, f"D9视图{index:02d}")
            self.assertEqual(response.status_code, 302)
        self.assertEqual(len(self._rows(self.user_a_id)), 20)

        response = client.post(
            "/customers/saved-views",
            data={"name": "D9第二十一条", "scope": "my"},
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("每人最多保存 20 个筛选视图", response.get_data(as_text=True))
        self.assertEqual(len(self._rows(self.user_a_id)), 20)

        response = self._save(client, "D9视图00", q="覆盖仍允许")
        self.assertEqual(response.status_code, 302)
        rows = self._rows(self.user_a_id)
        self.assertEqual(len(rows), 20)
        view = next(row for row in rows if row.name == "D9视图00")
        self.assertEqual(json.loads(view.params)["q"], "覆盖仍允许")

    def test_03_users_are_isolated_and_order_is_newest_first(self):
        client_a = self._client(self.user_a_id)
        client_b = self._client(self.user_b_id)
        self._save(client_a, "D9甲旧视图", q="甲")
        self._save(client_a, "D9甲新视图", q="甲新")
        self._save(client_b, "D9乙用户视图", q="乙")
        self._save(client_a, "D9甲旧视图", q="甲已刷新")

        body_a = client_a.get("/customers").get_data(as_text=True)
        body_b = client_b.get("/customers").get_data(as_text=True)
        self.assertIn("D9甲旧视图", body_a)
        self.assertIn("D9甲新视图", body_a)
        self.assertNotIn("D9乙用户视图", body_a)
        self.assertIn("D9乙用户视图", body_b)
        self.assertNotIn("D9甲旧视图", body_b)
        self.assertNotIn("D9甲新视图", body_b)
        saved_list = body_a[body_a.index('class="cl-saved-list"'):]
        self.assertLess(
            saved_list.index("D9甲旧视图"), saved_list.index("D9甲新视图"),
            "列表必须按 updated_at 倒序显示当前用户视图",
        )

    def test_04_delete_only_own_view(self):
        client_a = self._client(self.user_a_id)
        client_b = self._client(self.user_b_id)
        self._save(client_a, "仅甲可删", q="甲")

        response = client_b.post(
            "/customers/saved-views/delete",
            data={"name": "仅甲可删", "scope": "my"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(len(self._rows(self.user_a_id)), 1)

        response = client_a.post(
            "/customers/saved-views/delete",
            data={"name": "仅甲可删", "scope": "my"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self._rows(self.user_a_id), [])

    def test_05_new_client_reads_persisted_view_after_restart(self):
        self._save(
            self._client(self.user_a_id), "重启后仍存在",
            scope="coowner", q="持久化", region_code="310000",
        )

        restarted_client = self._client(self.user_a_id)
        response = restarted_client.get("/customers")
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn("重启后仍存在", body)
        self.assertIn("scope=coowner", body)
        self.assertIn("region_code=310000", body)
        with restarted_client.session_transaction() as sess:
            self.assertNotIn("customer_saved_views", sess)

    def test_06_write_forms_render_csrf_tokens(self):
        client = self._client(self.user_a_id)
        self._save(client, "CSRF表单")
        body = client.get("/customers").get_data(as_text=True)
        self.assertIn(
            'action="/customers/saved-views"', body,
            "保存表单路径必须保持不变",
        )
        self.assertIn(
            'action="/customers/saved-views/delete"', body,
            "删除表单路径必须保持不变",
        )
        self.assertGreaterEqual(body.count('name="csrf_token"'), 2)
        self.assertIn("保存到我的筛选", body)

    def test_07_name_is_required_and_capped_at_sixty(self):
        client = self._client(self.user_a_id)
        response = self._save(client, "   ")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self._rows(self.user_a_id), [])

        response = client.post(
            "/customers/saved-views",
            data={"name": "x" * 61, "scope": "my"},
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("不能超过 60 个字符", response.get_data(as_text=True))
        self.assertEqual(self._rows(self.user_a_id), [])

    def test_08_csrf_is_enforced_for_writes(self):
        client = self._client(self.user_a_id)
        self.app.config["WTF_CSRF_ENABLED"] = True
        try:
            response = client.post(
                "/customers/saved-views",
                data={"name": "无令牌", "scope": "my"},
            )
            self.assertEqual(response.status_code, 400)
            self.assertEqual(self._rows(self.user_a_id), [])

            body = client.get("/customers").get_data(as_text=True)
            match = re.search(
                r'name="csrf_token" value="([^"]+)"', body
            )
            self.assertIsNotNone(match)
            response = client.post(
                "/customers/saved-views",
                data={
                    "csrf_token": unescape(match.group(1)),
                    "name": "有令牌",
                    "scope": "my",
                },
            )
            self.assertEqual(response.status_code, 302)
            self.assertEqual(len(self._rows(self.user_a_id)), 1)
        finally:
            self.app.config["WTF_CSRF_ENABLED"] = False


if __name__ == "__main__":
    unittest.main(verbosity=2)
