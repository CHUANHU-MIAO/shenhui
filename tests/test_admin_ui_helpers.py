"""后台易用性契约：卡片搜索、长表格折叠、设置页每卡片保存与吸底保存条。

这些断言只盯渲染出来的骨架，不依赖浏览器：
1. /admin 的「账号清单」「部门管理」带搜索框、展开/收起按钮和 data-collapse=3；
2. 无匹配时用「没有匹配的记录」占位，不隐藏表头；
3. 设置页每张卡片右上角有 form 指向本页表单的保存按钮；
4. 设置页底部有 settings-savebar 浮动保存条；
5. admin-cards.js 静态资源随页面交付。
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_admin_ui_test")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import User  # noqa: E402


class AdminUiHelpersTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        with cls.app.app_context():
            init_db()
            admin = User.query.filter_by(username="admin").first()
            admin.must_change_password = False
            db.session.commit()
            cls.admin_id = admin.id
        cls.client = cls.app.test_client()
        with cls.client.session_transaction() as sess:
            sess["_user_id"] = str(cls.admin_id)
            sess["_fresh"] = True

    # ------------------------------------------------------- 管理页：搜索 + 折叠
    def test_admin_cards_have_search_and_collapse(self):
        """2026-12-16 导航拆分：/admin=账号管理（userTable）；deptTable 在部门管理页。"""
        html = self.client.get("/admin").get_data(as_text=True)
        for table_id in ("userTable",):
            with self.subTest(table=table_id):
                self.assertIn('data-card-search="%s"' % table_id, html)
                self.assertIn('data-card-toggle="%s"' % table_id, html)
                self.assertIn('id="%s" data-collapse="3"' % table_id, html)
        dept_html = self.client.get("/admin/departments").get_data(as_text=True)
        self.assertIn('data-card-search="deptTable"', dept_html)
        self.assertIn('data-card-toggle="deptTable"', dept_html)
        self.assertIn('id="deptTable" data-collapse="3"', dept_html)

        # 无匹配占位行存在（由 JS 按筛选结果显隐），表头保留
        self.assertIn("没有匹配的记录", html)
        self.assertIn("<thead>", html)

        # 每行都带过滤文本（账号：工号/姓名/部门/角色；部门：部门名/上级/简介）
        self.assertGreaterEqual(html.count('data-filter="'), 1)
        self.assertGreaterEqual(dept_html.count('data-filter="'), 1)
        self.assertRegex(html, r'data-filter="[^"]+"')

    def test_admin_page_loads_cards_script(self):
        html = self.client.get("/admin").get_data(as_text=True)
        self.assertIn("admin-cards.js", html)

        asset = ROOT / "shenhui_app" / "static" / "js" / "admin-cards.js"
        self.assertTrue(asset.exists(), "admin-cards.js 必须存在")
        source = asset.read_text(encoding="utf-8")
        for token in ("data-collapse", "filter-hidden", "collapse-hidden",
                      "展开全部", "没有匹配的记录"):
            self.assertIn(token, source)

    # ------------------------------------------------ 设置页：每卡片保存 + 吸底条
    def test_settings_cards_have_save_and_sticky_bar(self):
        cases = {
            "/settings": "mailForm",
            "/settings/ai": "aiForm",
            "/settings/api": "apiForm",
            "/settings/dingtalk": "dtForm",
            "/settings/basic": "basicForm",
        }
        for path, form_id in cases.items():
            with self.subTest(path=path):
                resp = self.client.get(path)
                self.assertEqual(resp.status_code, 200, path)
                html = resp.get_data(as_text=True)

                # 页头 + 每张卡 + 底部浮动条都会带同一个 form 指向
                self.assertGreaterEqual(
                    html.count('form="%s"' % form_id), 3,
                    "%s 应至少有页头、卡片、浮动条三处保存入口" % path,
                )
                self.assertIn('class="settings-savebar"', html)
                self.assertIn('type="submit" form="%s"' % form_id, html)
                self.assertIn("保存设置", html)

                # 卡片标题行仍保留（没有因为加按钮把标题结构改掉）
                self.assertIn('class="card-titlerow"', html)


if __name__ == "__main__":
    unittest.main()
